"""Independent atomic device configuration, delayed state and stream coordination."""
import copy
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import random
import threading

from .schema import Element, Fault, TOOLBOX, children, matches


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise Fault('INVALID_ARGUMENT', f'Duplicate JSON member {key}')
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (ValueError, UnicodeError) as exc:
        raise Fault('INVALID_ARGUMENT', 'Invalid JSON_IETF payload') from exc


class Device:
    def __init__(self, name, schema, state_dir=None, delay_range=(1, 5)):
        self.name, self.schema = name, schema
        self.condition = threading.Condition(threading.RLock())
        self.config = {}
        self.commit_id = 0
        self.temperature = '40.0'
        self.delay_range = delay_range
        self.activation_enabled = True
        self.suppress_notifications = False
        self.reject_subscriptions = False
        self.activation_delay_seconds = None
        self.timer = None
        self.generation = 0
        self.signature = None
        self.active = False
        self.closed = False
        self.streams = {}
        self.next_stream_id = 0
        self.counters = {'Capabilities': 0, 'Get': 0, 'Set': 0, 'Subscribe': 0,
                         'notifications': 0, 'activation_changes': 0}
        self.state_file = Path(state_dir) / (name + '.json') if state_dir else None
        self.expected = {}
        for side in ('left', 'right'):
            fixture = json.loads((TOOLBOX / f'simulator/fixtures/vpn-{side}.json').read_text())
            self.expected[side] = schema.flatten((), fixture)
        if self.state_file and self.state_file.exists():
            saved = strict_json(self.state_file.read_text())
            self.config = schema.flatten((), saved['config'])
            self.validate_references(self.config)
            self.commit_id = int(saved['commit_id'])
            self.temperature = self.validate_temperature(saved['temperature'])
            with self.condition:
                self.reconcile()

    @staticmethod
    def validate_temperature(value):
        if isinstance(value, bool):
            raise Fault('INVALID_ARGUMENT', 'Temperature must be numeric')
        try:
            temperature = Decimal(str(value))
            if not temperature.is_finite() or not 0 <= temperature <= 120 or temperature != temperature.quantize(Decimal('0.1')):
                raise InvalidOperation
            return str(temperature.quantize(Decimal('0.1')))
        except (ValueError, InvalidOperation):
            raise Fault('INVALID_ARGUMENT', 'Temperature must be 0–120 Celsius with at most one decimal place')

    def persist(self, config, commit_id, temperature):
        if self.state_file:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_file.with_suffix('.tmp')
            temporary.write_text(json.dumps({'format_version': 1, 'config': self.schema.tree(config),
                'commit_id': commit_id, 'temperature': temperature}, indent=2) + '\n')
            temporary.replace(self.state_file)

    def validate_references(self, leaves):
        # Enforce the actual references/when conditions exercised by the lab,
        # allowing incomplete staging until a full activation fixture exists.
        interfaces = {dict(e.keys)['name'] for path in leaves for e in path
                      if e.tag == 'openconfig-interfaces:interface' and e.keys}
        subinterfaces = {(dict(path[i - 2].keys).get('name'), dict(e.keys).get('index'))
                         for path in leaves for i, e in enumerate(path)
                         if e.tag == 'openconfig-interfaces:subinterface' and e.keys and i >= 2}
        policies = {dict(e.keys)['name'] for path in leaves for e in path
                    if e.tag == 'openconfig-routing-policy:policy-definition' and e.keys}
        for path, value in leaves.items():
            node = self.schema.node(tuple(e.tag for e in path))
            # List keys and their config mirrors must agree.
            if len(path) >= 3 and path[-2].tag.endswith(':config') and path[-3].keys:
                key = path[-1].tag.split(':', 1)[1]
                if key in dict(path[-3].keys) and str(value) != dict(path[-3].keys)[key]:
                    raise Fault('INVALID_ARGUMENT', f'List key/config mismatch: {key}')
            if path[-1].tag.endswith((':import-policy', ':export-policy')):
                if any(policy not in policies for policy in value):
                    raise Fault('INVALID_ARGUMENT', 'Policy reference does not exist')
            if path[-1].tag == 'openconfig-network-instance:interface' and node.keyword == 'leaf':
                if value not in interfaces:
                    raise Fault('INVALID_ARGUMENT', 'Interface reference does not exist')
            if path[-1].tag == 'openconfig-network-instance:subinterface':
                parent = path[:-1]
                interface = leaves.get(parent + (Element('openconfig-network-instance:interface'),))
                if interface is not None and (interface, str(value)) not in subinterfaces:
                    raise Fault('INVALID_ARGUMENT', 'Subinterface reference does not exist')
            if any(e.tag == 'openconfig-network-instance:bgp' for e in path):
                protocol = next(e for e in path if e.tag == 'openconfig-network-instance:protocol')
                if dict(protocol.keys).get('identifier') != 'openconfig-policy-types:BGP':
                    raise Fault('INVALID_ARGUMENT', 'BGP data requires a BGP protocol identifier')

    def apply(self, operations):
        """operations is ordered (delete, replace, update), with decoded paths/data."""
        with self.condition:
            if self.closed:
                raise Fault('UNAVAILABLE', 'Device is stopping')
            candidate = copy.deepcopy(self.config)
            for operation, path, value in operations:
                self.schema.supported(path, write=True)
                if operation == 'delete' and path and len(path) >= 2 and path[-2].keys:
                    if path[-1].tag.split(':', 1)[1] in dict(path[-2].keys):
                        raise Fault('INVALID_ARGUMENT', 'Delete the list entry rather than its key leaf')
                if operation in ('delete', 'replace'):
                    candidate = {key: data for key, data in candidate.items() if not matches(key, path)}
                if operation != 'delete':
                    candidate.update(self.schema.flatten(path, value))
            self.validate_references(candidate)
            if candidate != self.config:
                self.persist(candidate, self.commit_id + 1, self.temperature)
                self.config, self.commit_id = candidate, self.commit_id + 1
                self.reconcile()
                self.condition.notify_all()

    def default(self, path):
        node = self.schema.node(tuple(e.tag for e in path))
        default = node.search_one('default')
        return self.schema.scalar(node, default.arg, from_key=True) if default is not None else None

    def role(self):
        for side, expected in self.expected.items():
            if all(self.config.get(path, self.default(path)) == value for path, value in expected.items()):
                return side
        return None

    def reconcile(self):
        role = self.role()
        signature = (role, hashlib.sha256(json.dumps(self.schema.tree(self.config), sort_keys=True).encode()).hexdigest()) if role else None
        if signature == self.signature:
            return
        self.generation += 1
        generation = self.generation
        self.signature, self.active = signature, False
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if role and self.activation_enabled and not self.closed:
            delay = self.activation_delay_seconds if self.activation_delay_seconds is not None else random.uniform(*self.delay_range)
            self.timer = threading.Timer(delay, self.activate, (generation,))
            self.timer.daemon = True
            self.timer.start()

    def activate(self, generation):
        with self.condition:
            if not self.closed and generation == self.generation and self.signature and self.activation_enabled:
                self.active = True
                self.timer = None
                self.counters['activation_changes'] += 1
                self.condition.notify_all()

    def operational(self):
        data = {
            'openconfig-platform:components': {'component': [{'name': 'Chassis', 'state': {
                'temperature': {'instant': self.temperature}}}]},
            'Cisco-IOS-XR-install-oper:install': {'version': {'label': '25.4.1', 'hardware-info': 'IOSXR-LAB'}},
            'Cisco-IOS-XR-config-cfgmgr-exec-oper:config-manager': {'global': {'config-commit': {
                'Cisco-IOS-XR-config-cfgmgr-exec-augmented-oper:last-commit-id': str(self.commit_id)}}}}
        result = self.schema.flatten((), data, write=False)
        # A configured neighbor exists operationally before it becomes established.
        for path in self.config:
            if path[-1].tag == 'openconfig-network-instance:neighbor-address':
                neighbor = path[:-1] if path[-2].tag.endswith(':neighbor') else path[:-2]
                if not neighbor[-1].tag.endswith(':neighbor'):
                    continue
                for i, element in enumerate(neighbor):
                    for key, value in element.keys:
                        node = self.schema.node(tuple(e.tag for e in neighbor[:i + 1]))
                        key_node = next(c for c in children(node) if c.arg == key)
                        result[neighbor[:i + 1] + (Element(node.i_module.arg + ':' + key),)] = self.schema.scalar(key_node, value, from_key=True)
                state_path = neighbor + (Element('openconfig-network-instance:state'), Element('openconfig-network-instance:session-state'))
                result[state_path] = 'ESTABLISHED' if self.active else 'IDLE'
        return result

    def read(self, path, kind='ALL'):
        with self.condition:
            self.schema.supported(path)
            if kind == 'CONFIG':
                leaves = self.config
            elif kind in ('STATE', 'OPERATIONAL'):
                leaves = self.operational()
            else:
                leaves = dict(self.config)
                leaves.update(self.operational())
            records = self.schema.select(leaves, path)
            if not records and path and len(path) == 1 and path[0].tag in self.schema.empty_config_roots and kind == 'CONFIG':
                return [(path, {})]
            return records

    def controls(self, values):
        allowed = {'temperature', 'activation_enabled', 'suppress_notifications', 'activation_delay_seconds', 'reject_subscriptions'}
        if set(values) - allowed:
            raise Fault('INVALID_ARGUMENT', 'Unknown simulator control')
        with self.condition:
            temperature = self.validate_temperature(values.get('temperature', self.temperature))
            for name in ('activation_enabled', 'suppress_notifications', 'reject_subscriptions'):
                if name in values and not isinstance(values[name], bool):
                    raise Fault('INVALID_ARGUMENT', f'{name} must be boolean')
            delay = values.get('activation_delay_seconds', self.activation_delay_seconds)
            if delay is not None and (isinstance(delay, bool) or not isinstance(delay, (float, int)) or not 0.01 <= delay <= 60):
                raise Fault('INVALID_ARGUMENT', 'Test activation delay must be 0.01–60 seconds or null')
            self.persist(self.config, self.commit_id, temperature)
            self.temperature = temperature
            if 'suppress_notifications' in values:
                self.suppress_notifications = values['suppress_notifications']
            if 'reject_subscriptions' in values:
                self.reject_subscriptions = values['reject_subscriptions']
            if 'activation_enabled' in values or 'activation_delay_seconds' in values:
                self.activation_enabled = values.get('activation_enabled', self.activation_enabled)
                self.activation_delay_seconds = delay
                self.signature = None
                if self.timer:
                    self.timer.cancel()
                    self.timer = None
                self.generation += 1
                self.active = False
                self.reconcile()
            self.condition.notify_all()
            return self.status()

    def status(self):
        with self.condition:
            return {'device': self.name, 'commit_id': str(self.commit_id), 'temperature': float(self.temperature),
                    'active': self.active, 'generation': self.generation, 'role': self.role(),
                    'activation_pending': self.timer is not None,
                    'activation_enabled': self.activation_enabled, 'suppress_notifications': self.suppress_notifications,
                    'reject_subscriptions': self.reject_subscriptions,
                    'activation_delay_seconds': self.activation_delay_seconds,
                    'streams': copy.deepcopy(self.streams), 'counters': dict(self.counters)}

    def close(self):
        with self.condition:
            self.closed = True
            self.generation += 1
            if self.timer:
                self.timer.cancel()
                self.timer = None
            self.condition.notify_all()
