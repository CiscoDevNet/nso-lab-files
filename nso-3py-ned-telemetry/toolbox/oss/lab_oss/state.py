"""Bounded telemetry state, freshness, hysteresis and browser snapshots."""
from collections import deque
import copy
import json
import math
import threading
import time

DEVICES = ('xr-1', 'xr-2', 'xr-3', 'xr-4')


class State:
    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.revision = 0
        self.service = None
        self.northbound = {'connected': False, 'error': 'Connecting', 'events': 0,
                           'reconnects': 0, 'subscription': None}
        self.kafka = {'state': 'connecting', 'accepted': 0, 'rejected': 0, 'error': ''}
        self.readiness = {'ready': False, 'reason': 'Checking NSO and NED setup', 'devices': {}}
        self.monitoring = {'state': 'STOPPED', 'interval_seconds': '3', 'owned_count': 0}
        self.operation = {'id': 0, 'state': 'IDLE', 'kind': '', 'error': ''}
        self.temperatures = {name: {'temp': None, 'arrived_ms': None, 'record_ms': None,
            'hot': False, 'acknowledged': False, 'alarm_epoch': 0, 'history': deque(maxlen=120)} for name in DEVICES}
        self.offsets = {}

    def changed(self):
        # Caller holds condition; every browser gets a fresh snapshot, not a queue.
        self.revision += 1
        self.condition.notify_all()

    def update(self, field, value):
        with self.condition:
            setattr(self, field, value)
            self.changed()

    def freshness_ms(self):
        return (2 * float(self.monitoring.get('interval_seconds') or 3) + 2) * 1000

    def accept(self, value, topic, partition, offset, timestamp, now_ms=None):
        now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
        with self.condition:
            key = (topic, partition)
            previous = self.offsets.get(key, -1)
            self.offsets[key] = max(previous, offset)
            valid = (isinstance(value, dict) and set(value) == {'device', 'temp'}
                and value.get('device') in DEVICES
                and type(value.get('temp')) in (int, float) and math.isfinite(value['temp'])
                and 0 <= value['temp'] <= 120 and offset > previous
                and timestamp is not None and now - self.freshness_ms() <= timestamp <= now + 2000)
            if valid:
                entry = self.temperatures[value['device']]
                valid = entry['record_ms'] is None or timestamp >= entry['record_ms']
            if not valid:
                self.kafka['rejected'] += 1
                self.changed()
                return False
            entry['temp'], entry['arrived_ms'], entry['record_ms'] = value['temp'], now, timestamp
            entry['history'].append({'time': now, 'temp': value['temp']})
            if value['temp'] >= 80 and not entry['hot']:
                entry['hot'], entry['acknowledged'] = True, False
                entry['alarm_epoch'] += 1
            elif value['temp'] <= 75:
                entry['hot'], entry['acknowledged'] = False, False
            self.kafka.update(state='receiving', error='')
            self.kafka['accepted'] += 1
            self.changed()
            return True

    def acknowledge(self, device, epoch):
        with self.condition:
            entry = self.temperatures[device]
            if not entry['hot'] or entry['alarm_epoch'] != epoch:
                raise ValueError('Alarm changed; review the current alarm')
            entry['acknowledged'] = True
            self.changed()

    def snapshot(self, now_ms=None):
        now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
        with self.condition:
            temperatures = {}
            running = self.monitoring.get('state') == 'RUNNING'
            for name, entry in self.temperatures.items():
                item = {key: copy.deepcopy(value) for key, value in entry.items() if key != 'history'}
                item['history'] = list(entry['history'])
                item['stale'] = (not running or item['record_ms'] is None
                    or now - item['record_ms'] > self.freshness_ms()
                    or now - item['arrived_ms'] > self.freshness_ms())
                item['reachable'] = self.readiness.get('devices', {}).get(name, False)
                temperatures[name] = item
            service = copy.deepcopy(self.service)
            pair = [] if service is None else [service.get('left-device'), service.get('right-device')]
            candidates = sorted((name for name, item in temperatures.items()
                if name not in pair and item['reachable'] and not item['stale']
                and not item['hot'] and item['temp'] <= 75), key=lambda name: (temperatures[name]['temp'], name))
            suggestions = []
            if (service and service.get('state') == 'ACTIVE' and self.northbound['connected']
                    and self.readiness['ready']):
                for device in pair:
                    if temperatures[device]['hot'] and not temperatures[device]['stale']:
                        suggestions.append({'from': device, 'to': candidates[0] if candidates else None,
                            'generation': service['generation'], 'alarm_epoch': temperatures[device]['alarm_epoch']})
            return {'revision': self.revision, 'time_ms': now, 'readiness': copy.deepcopy(self.readiness),
                'northbound': copy.deepcopy(self.northbound), 'kafka': copy.deepcopy(self.kafka),
                'monitoring': copy.deepcopy(self.monitoring), 'operation': copy.deepcopy(self.operation),
                'service': service, 'temperatures': temperatures, 'candidates': candidates,
                'suggestions': suggestions, 'freshness_ms': self.freshness_ms()}


def decode_record(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate Kafka JSON field')
            result[key] = value
        return result
    if len(data) > 4096:
        raise ValueError('Oversized Kafka record')
    return json.loads(data, object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Non-finite number')))
