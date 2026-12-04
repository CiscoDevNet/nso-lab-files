"""Verified NSO RESTCONF and simulator operations. Credentials stay here."""
import time
from urllib.parse import quote
from xml.etree import ElementTree as ET
import requests

VPN = '/data/lab-vpn:lab-vpn'
JSON = {'Accept': 'application/yang-data+json', 'Content-Type': 'application/yang-data+json'}
XML = {'Accept': 'application/yang-data+xml', 'Content-Type': 'application/yang-data+xml'}
SN = 'urn:ietf:params:xml:ns:yang:ietf-subscribed-notifications'
YP = 'urn:ietf:params:xml:ns:yang:ietf-yang-push'


def local(tag):
    return tag.rsplit('}', 1)[-1].split(':')[-1]


def member(obj, name, default=None):
    return next((v for k, v in obj.items() if local(k) == name), default)


class Restconf:
    def __init__(self, base, user, password, simulator):
        self.base, self.auth, self.simulator = base.rstrip('/') + '/restconf', (user, password), simulator.rstrip('/')

    def request(self, method, path, missing=False, **kwargs):
        response = requests.request(method, self.base + path, auth=self.auth,
            headers=kwargs.pop('headers', JSON), timeout=kwargs.pop('timeout', (3, 15)), **kwargs)
        if missing and response.status_code == 404:
            return None
        if not response.ok:
            raise RuntimeError(f'NSO {method} {path.split("?")[0]}: {response.status_code} {response.text[:600]}')
        return response

    def get(self, path, missing=False):
        response = self.request('GET', path, missing)
        return {} if response is None or not response.content else response.json()

    def service(self, config=False):
        body = self.get(VPN + '?content=' + ('config' if config else 'all'), missing=True)
        container = member(body, 'lab-vpn', {})
        return member(container, 'vpn', [])

    def create(self, name, left, right, mode):
        self.request('POST', VPN, json={'lab-vpn:vpn': [{'name': name, 'left-device': left,
            'right-device': right, 'delivery-mode': mode}]})

    def delete(self, name):
        self.request('DELETE', VPN + '/vpn=' + quote(name, safe=''))

    def action(self, path, inputs=None):
        response = self.request('POST', '/operations' + path,
            json={'input': inputs or {}})
        return member(response.json(), 'output', {}) if response.content else {}

    def monitor(self, action, inputs=None):
        result = self.action('/lab-temperature:lab-temperature/' + action, inputs)
        return __import__('json').loads(result['json']) if action == 'inspect' else result

    def connect(self, name):
        reply = self.action('/tailf-ncs:devices/device=' + name + '/connect')
        if member(reply, 'result') is not True:
            raise RuntimeError('Cannot connect ' + name + ': ' + str(member(reply, 'info', '')))

    def ready(self, devices):
        packages = member(self.get('/data/tailf-ncs:packages'), 'packages', {}).get('package', [])
        up = {p['name'] for p in packages if 'up' in member(p, 'oper-status', {})}
        required = {'lab-vpn', 'lab-temperature', 'lab-temperature-kafka', 'ned-telemetry-plugin-api'}
        if not required <= up:
            raise ValueError('Lab packages unavailable; rerun setup/start: ' + ', '.join(sorted(required - up)))
        reachable = {}
        for name in devices:
            self.connect(name)
            # OPTIONS checks the mounted schema even when the container has no
            # configuration. Missing NED schemas cannot resolve this resource.
            self.request('OPTIONS', '/data/tailf-ncs:devices/device=' + name +
                '/config/openconfig-platform:components')
            reachable[name] = True
        return reachable

    def wait_removed(self, generation, devices, stop):
        prefix = 'lab-vpn-' + generation.replace('-', '') + '-'
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not stop.is_set():
            names = []
            for name in devices:
                body = self.get('/data/tailf-ncs:devices/device=' + name + '/telemetry/subscription?content=config', True)
                names.extend(s['name'] for s in member(body, 'subscription', []))
            body = self.get('/data/tailf-kicker:kickers?content=config', True)
            names.extend(k['id'] for k in member(member(body, 'kickers', {}), 'telemetry-kicker', []))
            if not any(name.startswith(prefix) for name in names):
                return
            stop.wait(0.1)
        raise TimeoutError('Old activation resources have not been removed')

    def temperature(self, device, value):
        response = requests.put(self.simulator + '/devices/' + device + '/temperature',
            json={'temperature': value}, timeout=(2, 3))
        response.raise_for_status()
        # Never copy the simulator temperature response into telemetry state.
