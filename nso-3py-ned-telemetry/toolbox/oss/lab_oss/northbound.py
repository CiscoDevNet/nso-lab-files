"""Own one NSO YANG-PUSH stream; apply structural XML patches, never poll state."""
import base64
import copy
import http.client
import logging
import re
import socket
import threading
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from .restconf import SN, YP, XML, local, member

LOG = logging.getLogger(__name__)
NS = 'urn:nso-telemetry-lab:vpn'
KEYS = {'vpn': 'name', 'deployment': 'generation', 'participant': 'device'}


def value(node):
    if not len(node):
        if local(node.tag) == 'ready':
            return node.text == 'true'
        return node.text or ''
    result = {}
    for child in node:
        name = local(child.tag)
        if name in KEYS:
            result.setdefault(name, []).append(value(child))
        else:
            result[name] = value(child)
    return result


def merge(target, source):
    for name, incoming in source.items():
        if name in KEYS:
            entries = target.setdefault(name, [])
            key = KEYS[name]
            for item in incoming:
                existing = next((entry for entry in entries if entry[key] == item[key]), None)
                if existing is None:
                    entries.append(copy.deepcopy(item))
                else:
                    merge(existing, item)
        elif isinstance(incoming, dict):
            merge(target.setdefault(name, {}), incoming)
        else:
            target[name] = incoming


def segments(path):
    result = []
    # Keys in this lab are validated names, UUIDs and xr-N: no escaped slashes.
    for part in path.strip('/').split('/'):
        # NSO emits RESTCONF instance identifiers (vpn=demo), including in
        # XML YANG-PUSH notifications. Also accept the verified XPath form.
        if '=' in part and '[' not in part:
            name, identity = part.split('=', 1)
            name, identity = local(name), unquote(identity)
            if name not in KEYS or not re.fullmatch(r'[\w-]+', identity):
                raise ValueError('Unexpected RESTCONF YANG-PUSH list key')
            result.append((name, KEYS[name], identity))
            continue
        match = re.fullmatch(r"(?:[\w-]+:)?([\w-]+)(?:\[(?:[\w-]+:)?([\w-]+)=(['\"])([^'\"]+)\3\])?", part)
        if not match:
            raise ValueError('Unsupported YANG-PUSH target: ' + path)
        name, key, _, identity = match.groups()
        if key and KEYS.get(name) != key:
            raise ValueError('Unexpected YANG-PUSH list key')
        result.append((name, key, identity))
    if not result or result[0][0] != 'lab-vpn':
        raise ValueError('Unexpected YANG-PUSH root')
    return result[1:]


def apply_notification(tree, payload, subscription):
    notification = ET.fromstring(payload)
    change = notification.find('{' + YP + '}push-change-update')
    full = notification.find('{' + YP + '}push-update')
    event = change if change is not None else full
    if event is None:
        # Subscription control notifications are not service data.
        return False
    if event.findtext('{' + YP + '}id') != str(subscription):
        raise ValueError('YANG-PUSH subscription identity mismatch')
    if full is not None:
        roots = list(full.iter('{' + NS + '}lab-vpn'))
        tree.clear()
        if roots:
            tree.update(value(roots[0]))
        return True
    for edit in change.iter():
        if local(edit.tag) != 'edit':
            continue
        fields = {local(node.tag): node for node in edit}
        operation = fields['operation'].text
        parts = segments(fields['target'].text)
        if not parts:
            if operation in ('delete', 'remove', 'replace'):
                tree.clear()
            if operation not in ('delete', 'remove'):
                for node in fields['value']:
                    merge(tree, value(node))
            continue
        parent = tree
        for name, key, identity in parts[:-1]:
            if key:
                entries = parent.setdefault(name, [])
                item = next((entry for entry in entries if entry[key] == identity), None)
                if item is None:
                    item = {key: identity}
                    entries.append(item)
                parent = item
            else:
                parent = parent.setdefault(name, {})
        name, key, identity = parts[-1]
        if operation in ('delete', 'remove', 'replace'):
            if key:
                parent[name] = [entry for entry in parent.get(name, []) if entry[key] != identity]
            else:
                parent.pop(name, None)
        if operation in ('delete', 'remove'):
            continue
        if operation not in ('create', 'merge', 'replace', 'insert'):
            raise ValueError('Unsupported YANG-PUSH operation ' + operation)
        for node in fields['value']:
            if not node.tag.startswith('{' + NS + '}'):
                raise ValueError('Unexpected service data namespace')
            node_name = local(node.tag)
            merge(parent, {node_name: [value(node)] if node_name in KEYS else value(node)})
    return True


class Northbound:
    def __init__(self, rest, state, stop):
        self.rest, self.state, self.stop = rest, state, stop
        self.tree = {}
        self.socket = None
        self.lock = threading.RLock()
        self.ids = set()
        self.events = []  # No unbounded event archive: only the last 20 diagnostics.

    def publish(self, source):
        services = self.tree.get('vpn', [])
        service = copy.deepcopy(services[0]) if services else None
        if service:
            deployment = next((d for d in service.get('deployment', [])
                if d['generation'] == service.get('generation')), {})
            service['state'] = deployment.get('operational-state', 'PROVISIONING')
            service['failure'] = deployment.get('failure-reason', '')
            service['participants'] = deployment.get('participant', [])
            service['source'] = source
        self.state.update('service', service)

    def configuration(self):
        services = self.rest.service(config=True)
        with self.lock:
            old = {entry['name']: entry for entry in self.tree.get('vpn', [])}
            for entry in services:
                entry['deployment'] = old.get(entry['name'], {}).get('deployment', [])
            self.tree['vpn'] = services
            self.publish('configuration; activation awaits YANG-PUSH')

    def disconnected(self, error):
        with self.state.condition:
            self.state.northbound.update(connected=False, error=str(error)[:600], subscription=None)
            self.state.changed()

    def interrupt(self):
        # Interrupt our own blocking HTTP read, including idle streams.
        with self.lock:
            active = self.socket
        if active is not None:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def delete_ids(self):
        for identity in list(self.ids):
            try:
                self.rest.request('POST', '/operations/ietf-subscribed-notifications:delete-subscription', missing=True,
                    headers=XML, data=f'<input xmlns="{SN}"><id>{identity}</id></input>', timeout=(2, 3))
                self.ids.discard(identity)
            except Exception as error:
                if 'ietf-subscribed-notifications:no-such-subscription' in str(error):
                    self.ids.discard(identity)
                else:
                    LOG.warning('Subscription cleanup %s: %s', identity, error)

    def run(self):
        while not self.stop.is_set():
            if not self.state.snapshot()['readiness']['ready']:
                self.disconnected('Waiting for NED model and service setup')
                self.stop.wait(1)
                continue
            connection = response = None
            try:
                self.delete_ids()
                if self.ids:
                    raise RuntimeError('Previous subscription cleanup is pending')
                payload = f'''<input xmlns="{SN}" xmlns:yp="{YP}">
                  <yp:datastore>operational</yp:datastore>
                  <yp:datastore-xpath-filter>/lab-vpn</yp:datastore-xpath-filter>
                  <yp:on-change><yp:dampening-period>0</yp:dampening-period></yp:on-change></input>'''
                reply = self.rest.request('POST', '/operations/ietf-subscribed-notifications:establish-subscription',
                    headers=XML, data=payload, timeout=(2, 5))
                identity = next(node.text for node in ET.fromstring(reply.content).iter() if local(node.tag) == 'id')
                if not identity.isdecimal():
                    raise ValueError('Invalid subscription identity')
                self.ids.add(identity)
                url = urlsplit(self.rest.base + '/subscriptions/' + identity)
                cls = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
                connection = cls(url.hostname, url.port, timeout=3)
                connection.connect()
                with self.lock:
                    self.socket = connection.sock
                connection.request('GET', url.path, headers={'Accept': 'text/event-stream',
                    'Authorization': 'Basic ' + base64.b64encode(':'.join(self.rest.auth).encode()).decode()})
                response = connection.getresponse()
                if response.status != 200:
                    raise RuntimeError('NSO SSE HTTP ' + str(response.status))
                self.socket.settimeout(None)
                # One snapshot per connection covers pre-existing CLI deployments
                # and reconnect gaps. All subsequent activation changes are patches.
                snapshot = self.rest.service()
                with self.lock:
                    self.tree = {'vpn': snapshot}
                    self.publish('reconciled on stream connection')
                with self.state.condition:
                    self.state.northbound.update(connected=True, error='', subscription=identity)
                    self.state.northbound['reconnects'] += 1
                    self.state.changed()
                data, size = [], 0
                while not self.stop.is_set():
                    line = response.readline(65537)
                    if not line:
                        raise ConnectionError('NSO YANG-PUSH stream disconnected')
                    size += len(line)
                    if len(line) > 65536 or size > 1024 * 1024:
                        raise ValueError('Oversized YANG-PUSH event')
                    line = line.decode('utf-8').rstrip('\r\n')
                    if line.startswith('data:'):
                        data.append(line[5:].lstrip())
                    elif not line:
                        if data:
                            payload = '\n'.join(data)
                            LOG.debug('YANG_PUSH %s', payload)
                            with self.lock:
                                if apply_notification(self.tree, payload, identity):
                                    if any(not entry.get('generation') for entry in self.tree.get('vpn', [])):
                                        # An operational creation for a service
                                        # provisioned through CLI need not carry
                                        # its parent configuration. Read only
                                        # config; activation still comes above.
                                        self.configuration()
                                    self.events = (self.events + [payload])[-20:]
                                    self.publish('YANG-PUSH')
                                    with self.state.condition:
                                        self.state.northbound['events'] += 1
                                        self.state.changed()
                        data, size = [], 0
            except Exception as error:
                if not self.stop.is_set():
                    LOG.warning('Northbound: %s', error)
                self.disconnected(error)
            finally:
                with self.lock:
                    self.socket = None
                if response is not None:
                    response.close()
                if connection is not None:
                    connection.close()
                self.delete_ids()
            self.stop.wait(1)
        self.disconnected('OSS stopped')
