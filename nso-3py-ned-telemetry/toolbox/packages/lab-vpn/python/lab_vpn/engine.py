"""Reconcile committed intent without polling devices for activation."""
import threading
import time
import uuid

import ncs

from .contract import DEVICES, OWNED, model_path, resource_name, xpath
from .decode import raw_payload, state_value
from .state import advance


def now_ms():
    return time.time_ns() // 1_000_000


def configured(root):
    result = []
    for service in root.lv__lab_vpn.vpn:
        # A read-only view can observe deletion after list-key iteration.
        generation = service.generation
        mode, left, right, timeout = (service.delivery_mode, service.left_device,
                                      service.right_device, service.activation_timeout)
        if any(value is None for value in (generation, mode, left, right, timeout)):
            continue
        result.append({'name':str(service.name), 'generation':str(generation), 'mode':str(mode),
                       'left':str(left), 'right':str(right), 'timeout':int(timeout)})
    return result


class Engine:
    def __init__(self, log):
        self.log = log
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.epoch = uuid.uuid4().hex[:8]
        self.initialized = set()
        self.commit_seen = {}
        self.thread = threading.Thread(target=self.run, name='lab-vpn-reconcile', daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        self.thread.join(timeout=15)
        if self.thread.is_alive():
            self.log.error('Lab VPN worker did not stop within 15 seconds')

    def changed(self, timestamp, generations):
        with self.lock:
            self.commit_seen.update({generation: timestamp for generation in generations})
        self.wake.set()

    def run(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                with self.lock:
                    delay = self.reconcile()
            except Exception as error:
                self.log.exception('Lab VPN reconciliation failed: ' + str(error))
                try:
                    with self.lock:
                        self.fail_current(str(error))
                    self.worker_state('ERROR', str(error))
                except Exception:
                    self.log.exception('Cannot record worker failure')
                delay = 1  # Retry backend/resource failures; never read live-status.
            self.wake.wait(delay)

    def fail_current(self, error):
        with ncs.maapi.single_read_trans('admin', 'lab-vpn') as th:
            specs = configured(ncs.maagic.get_root(th))
        with ncs.maapi.single_write_trans('admin', 'lab-vpn', db=ncs.OPERATIONAL) as th:
            root = ncs.maagic.get_root(th)
            for spec in specs:
                if spec['name'] not in root.lv__lab_vpn.vpn:
                    continue
                records = root.lv__lab_vpn.vpn[spec['name']].deployment
                if spec['generation'] in records:
                    record = records[spec['generation']]
                    record.operational_state = 'FAILED'
                    record.failure_reason = 'Telemetry resource reconciliation failed: ' + error
            th.apply()

    def worker_state(self, state, error=''):
        with ncs.maapi.single_write_trans('admin', 'lab-vpn', db=ncs.OPERATIONAL) as th:
            node = ncs.maagic.get_root(th).lv__lab_vpn.worker
            node.state, node.last_error = state, error
            th.apply()

    def initialize(self, spec):
        generation = spec['generation']
        with ncs.maapi.single_write_trans('admin', 'lab-vpn', db=ncs.OPERATIONAL) as th:
            if spec['name'] not in ncs.maagic.get_root(th).lv__lab_vpn.vpn:
                return
            records = ncs.maagic.get_root(th).lv__lab_vpn.vpn[spec['name']].deployment
            for record in list(records):
                if str(record.generation) != generation:
                    del records[record.generation]
            exists = generation in records
            record = records[generation] if exists else records.create(generation)
            moment = now_ms()
            if not exists:
                record.operational_state = 'PROVISIONING'
                record.started_at_ms = self.commit_seen.get(generation, moment)
                record.deadline_ms = int(record.started_at_ms) + spec['timeout'] * 1000
                record.failure_reason = ''
            elif str(record.operational_state) == 'ACTIVE':
                # A restart requires fresh snapshot evidence, never persisted ACTIVE alone.
                record.operational_state = 'PROVISIONING'
                record.deadline_ms = moment + spec['timeout'] * 1000
                record.failure_reason = ''
            record.delivery_mode, record.stream_epoch = spec['mode'], self.epoch
            record.participant.delete()
            for role in ('left', 'right'):
                participant = record.participant.create(spec[role])
                participant.role, participant.ready = role, False
                participant.notifications = 0
                participant.subscription = resource_name(generation, self.epoch, role)
            th.apply()
        self.initialized.add(generation)

    @staticmethod
    def current(root, spec):
        services = root.lv__lab_vpn.vpn
        return (spec['name'] in services and str(services[spec['name']].generation) == spec['generation'])

    @ncs.maapi.retry_on_conflict()
    def remove_pair(self, device, name):
        with ncs.maapi.single_write_trans('admin', 'lab-vpn-resources') as th:
            root = ncs.maagic.get_root(th)
            subscriptions = root.devices.device[device].telemetry.subscription
            if name in subscriptions:
                del subscriptions[name]
            kickers = root.kicker__kickers.telemetry_kicker
            if name in kickers:
                del kickers[name]
            th.apply()

    @ncs.maapi.retry_on_conflict()
    def create_pair(self, spec, role):
        name = resource_name(spec['generation'], self.epoch, role)
        with ncs.maapi.single_write_trans('admin', 'lab-vpn-resources') as th:
            root = ncs.maagic.get_root(th)
            if not self.current(root, spec):
                return
            subscription = root.devices.device[spec[role]].telemetry.subscription
            kickers = root.kicker__kickers.telemetry_kicker
            if name in subscription and name in kickers:
                return
            sub = subscription.create(name)
            sub.local_user, sub.datastore, sub.xpath = 'admin', 'operational', xpath(role)
            sub.on_change.create()
            sub.setting.create('updates-only').value = 'false'
            if spec['mode'] == 'raw':
                sub.setting.create('force-raw').value = 'true'
            kicker = kickers.create(name)
            kicker.selector_expr = f"$DEVICE='{spec[role]}' and $SUBSCRIPTION_NAME='{name}'"
            # A stable root action also accepts callbacks queued before undeploy.
            kicker.kick_node = '/lv:lab-vpn'
            kicker.action_name, kicker.serializer = 'activation', 1
            th.apply()

    def reconcile(self):
        with ncs.maapi.single_read_trans('admin', 'lab-vpn') as th:
            root = ncs.maagic.get_root(th)
            specs = configured(root)
            existing = {(str(d.name), str(s.name)) for d in root.devices.device for s in d.telemetry.subscription
                        if OWNED.fullmatch(str(s.name))}
            orphan_kickers = {str(k.id) for k in root.kicker__kickers.telemetry_kicker if OWNED.fullmatch(str(k.id))}
        generations = {spec['generation'] for spec in specs}
        self.initialized.intersection_update(generations)
        self.commit_seen = {key:value for key,value in self.commit_seen.items() if key in generations}
        for spec in specs:
            if spec['generation'] not in self.initialized:
                self.initialize(spec)
        desired = {(spec[role], resource_name(spec['generation'], self.epoch, role))
                   for spec in specs for role in ('left', 'right')}
        for device, name in sorted(existing - desired):
            self.remove_pair(device, name)
            orphan_kickers.discard(name)
        # A partially removed pair may leave only its kicker. Remove it in its
        # own transaction; the unused device argument selects no external data.
        for name in sorted(orphan_kickers - {name for _, name in desired}):
            self.remove_pair(DEVICES[0], name)
        for spec in specs:
            for role in ('left', 'right'):
                if self.stopped.is_set():
                    return None
                self.create_pair(spec, role)
            self.transition(spec)
        self.worker_state('READY')
        deadlines = []
        with ncs.maapi.single_read_trans('admin', 'lab-vpn', db=ncs.OPERATIONAL) as th:
            root = ncs.maagic.get_root(th)
            for spec in specs:
                if spec['name'] not in root.lv__lab_vpn.vpn:
                    continue
                records = root.lv__lab_vpn.vpn[spec['name']].deployment
                if spec['generation'] in records:
                    record = records[spec['generation']]
                    if str(record.operational_state) == 'PROVISIONING' and record.deadline_ms is not None:
                        deadlines.append(max(0, (int(record.deadline_ms) - now_ms()) / 1000))
        return min(deadlines) if deadlines else None

    def transition(self, spec, device=None, signal=None):
        with ncs.maapi.single_write_trans('admin', 'lab-vpn', db=ncs.OPERATIONAL) as th:
            root = ncs.maagic.get_root(th)
            services = root.lv__lab_vpn.vpn
            if spec['name'] not in services:
                return
            records = services[spec['name']].deployment
            if spec['generation'] not in records:
                return
            record = records[spec['generation']]
            if record.deadline_ms is None:
                return  # Configuration deletion already cleared this operational record.
            ready = {str(p.device): bool(p.ready) for p in record.participant}
            state, ready, reason = advance(str(record.operational_state), ready, int(record.deadline_ms),
                                          now_ms(), device, signal)
            record.operational_state = state
            if reason:
                record.failure_reason = reason
            if device is not None and signal is not None:
                participant = record.participant[device]
                participant.last_session_state = signal
                participant.notifications = int(participant.notifications) + 1
            for name, value in ready.items():
                record.participant[name].ready = value
            th.apply()

    def notification(self, device, subscription, kicker, tid):
        with self.lock:
            with ncs.maapi.single_read_trans('admin', 'lab-vpn') as th:
                specs = configured(ncs.maagic.get_root(th))
            if not specs:
                return
            spec = specs[0]
            role = next((r for r in ('left', 'right') if spec[r] == device), None)
            if role is None or subscription != resource_name(spec['generation'], self.epoch, role) or kicker != subscription:
                return
            if spec['generation'] not in self.initialized:
                self.initialize(spec)
            try:
                with ncs.maapi.Maapi() as maapi:
                    with maapi.attach(tid) as notification:
                        if spec['mode'] == 'raw':
                            raw = ncs.maagic.get_root(notification).devices.device[device].telemetry.raw_telemetry
                            signal = raw_payload(str(raw), role) if raw is not None else None
                        else:
                            observed = []
                            expected = model_path(device, role)
                            def visit(path, operation, old, new):
                                path_string = str(path)
                                if path_string == expected and new is not None:
                                    observed.append(state_value(str(ncs.maagic.get_node(notification, path))))
                                elif operation == ncs.MOP_DELETED and (path_string == expected or expected.startswith(path_string + '/')):
                                    observed.append('IDLE')
                                return ncs.ITER_RECURSE
                            notification.diff_iterate(visit, 0)
                            signal = observed[-1] if observed else None
            except (ValueError, TypeError, KeyError) as error:
                self.log.warning(f'Ignored malformed {spec["mode"]} activation for {device}: {error}')
                return
            if signal is not None:
                self.transition(spec, device, signal)
                self.wake.set()
