"""OSS orchestration; configuration operations serialize, telemetry stays event driven."""
from concurrent.futures import ThreadPoolExecutor
import logging
import math
import threading
import time

from kafka import KafkaConsumer, TopicPartition
from .northbound import Northbound
from .restconf import VPN, member
from .state import DEVICES, State, decode_record

LOG = logging.getLogger(__name__)


class KafkaListener:
    def __init__(self, state, stop, broker, topic):
        self.state, self.stop, self.broker, self.topic = state, stop, broker, topic
        self.positions = {}

    def run(self):
        while not self.stop.is_set():
            consumer = None
            try:
                consumer = KafkaConsumer(bootstrap_servers=self.broker, api_version=(2, 6),
                    enable_auto_commit=False, group_id=None, request_timeout_ms=3000,
                    session_timeout_ms=2000, fetch_max_wait_ms=200, consumer_timeout_ms=1000,
                    max_partition_fetch_bytes=65536, fetch_max_bytes=262144)
                partitions = consumer.partitions_for_topic(self.topic)
                if not partitions or len(partitions) > 16:
                    raise RuntimeError('Kafka topic missing or unsupported partition count')
                assigned = [TopicPartition(self.topic, p) for p in sorted(partitions)]
                consumer.assign(assigned)
                for partition in assigned:
                    if partition in self.positions:
                        consumer.seek(partition, self.positions[partition])
                    else:
                        consumer.seek_to_end(partition)
                        # Resolve latest before telling the learner it is ready.
                        self.positions[partition] = consumer.position(partition)
                with self.state.condition:
                    self.state.kafka.update(state='listening', error='')
                    self.state.changed()
                while not self.stop.is_set():
                    for records in consumer.poll(timeout_ms=500, max_records=64).values():
                        for record in records:
                            self.positions[TopicPartition(record.topic, record.partition)] = record.offset + 1
                            try:
                                value = decode_record(record.value)
                                if record.key is None or record.key.decode() != value.get('device') or record.timestamp_type != 0:
                                    raise ValueError('Invalid temperature identity or timestamp metadata')
                                self.state.accept(value, record.topic, record.partition, record.offset, record.timestamp)
                            except (ValueError, UnicodeError, AttributeError, TypeError):
                                with self.state.condition:
                                    self.state.kafka['rejected'] += 1
                                    self.state.changed()
                    snapshot = self.state.snapshot()
                    if all(item['stale'] for item in snapshot['temperatures'].values()):
                        with self.state.condition:
                            self.state.kafka['state'] = 'waiting for fresh samples'
            except Exception as error:
                LOG.warning('Kafka consumer: %s', error)
                with self.state.condition:
                    self.state.kafka.update(state='disconnected', error=str(error)[:300])
                    self.state.changed()
            finally:
                if consumer is not None:
                    consumer.close(autocommit=False)
            self.stop.wait(1)


class App:
    def __init__(self, rest, broker, broker_port, topic):
        self.rest, self.broker_port, self.topic = rest, broker_port, topic
        self.state, self.stop = State(), threading.Event()
        self.northbound = Northbound(rest, self.state, self.stop)
        self.kafka = KafkaListener(self.state, self.stop, broker, topic)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='oss-operation')
        self.health_lock = threading.Lock()
        self.threads = []

    def start(self):
        for name, function in [('yang-push', self.northbound.run), ('kafka', self.kafka.run), ('readiness', self.health)]:
            thread = threading.Thread(target=function, name='oss-' + name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def refresh(self):
        with self.health_lock:
            try:
                reachable = self.rest.ready(DEVICES)
                self.state.update('readiness', {'ready': True, 'reason': 'NED models, packages and devices ready',
                                              'devices': reachable})
                self.state.update('monitoring', self.rest.monitor('inspect'))
            except Exception as error:
                self.state.update('readiness', {'ready': False, 'reason': str(error)[:700],
                                              'devices': {name: False for name in DEVICES}})
            return self.state.snapshot()['readiness']

    def health(self):
        while not self.stop.is_set():
            self.refresh()
            self.stop.wait(8)

    def submit(self, kind, inputs):
        allowed = {'provision', 'undeploy', 'retry', 'monitor-start', 'monitor-stop', 'migrate', 'refresh'}
        if kind not in allowed:
            raise ValueError('Unknown operation')
        with self.state.condition:
            if self.stop.is_set() or self.state.operation['state'] == 'RUNNING':
                raise ValueError('Another operation is running; wait for its result')
            identity = self.state.operation['id'] + 1
            self.state.operation = {'id': identity, 'state': 'RUNNING', 'kind': kind, 'error': ''}
            self.state.changed()
        self.executor.submit(self.execute, kind, inputs)
        return identity

    def require_ready(self):
        if not self.refresh()['ready']:
            raise ValueError(self.state.snapshot()['readiness']['reason'])
        if not self.state.snapshot()['northbound']['connected']:
            raise ValueError('NSO YANG-PUSH is disconnected; reconnect before provisioning')

    def await_active(self, generation):
        deadline = time.monotonic() + 35
        with self.state.condition:
            while not self.stop.is_set() and time.monotonic() < deadline:
                service = self.state.service
                if service and service.get('generation') == generation:
                    if service['state'] == 'FAILED':
                        raise RuntimeError('Service activation failed: ' + service.get('failure', ''))
                    if service['state'] == 'ACTIVE' and self.state.northbound['connected']:
                        return
                self.state.condition.wait(timeout=0.5)
        raise TimeoutError('Activation not confirmed by NSO YANG-PUSH; inspect service and retry')

    def create(self, name, left, right, mode):
        self.rest.create(name, left, right, mode)
        self.northbound.configuration()
        service = self.state.snapshot()['service']
        if not service:
            raise RuntimeError('Created service is missing')
        self.await_active(service['generation'])

    def remove(self, service):
        self.rest.delete(service['name'])
        self.northbound.configuration()
        try:
            self.rest.wait_removed(service['generation'], DEVICES, self.stop)
        except Exception as error:
            raise RuntimeError('Service removed, but activation resource cleanup is incomplete: ' + str(error)) from error

    def monitor_action(self, action, inputs=None):
        # Keep the background readiness snapshot from overwriting this action's
        # newer lifecycle result with an earlier inspect response.
        with self.health_lock:
            self.rest.monitor(action, inputs)
            self.state.update('monitoring', self.rest.monitor('inspect'))

    def execute(self, kind, inputs):
        try:
            if kind == 'refresh':
                self.refresh()
            elif kind == 'monitor-stop':
                self.monitor_action('stop')
            elif kind == 'monitor-start':
                self.require_ready()
                interval = inputs.get('interval', '3')
                self.monitor_action('start', {'interval-seconds': str(interval), 'broker-port': self.broker_port, 'topic': self.topic})
            else:
                if kind != 'undeploy':
                    self.require_ready()
                self.northbound.configuration()
                current = self.state.snapshot()['service']
                if kind == 'provision':
                    left, right, mode = inputs.get('left'), inputs.get('right'), inputs.get('mode', 'model')
                    if left not in DEVICES or right not in DEVICES or left == right or mode not in ('model', 'raw'):
                        raise ValueError('Choose two distinct devices and model or raw delivery')
                    if current:
                        raise ValueError('A service already exists; undeploy it first')
                    self.create('demo', left, right, mode)
                elif kind == 'undeploy':
                    if current:
                        self.remove(current)
                elif kind == 'retry':
                    if not current:
                        raise ValueError('No service to retry; provision one')
                    self.rest.action('/lab-vpn:lab-vpn/vpn=' + current['name'] + '/retry')
                    self.northbound.configuration()
                    self.await_active(self.state.snapshot()['service']['generation'])
                elif kind == 'migrate':
                    self.migrate(inputs, current)
            with self.state.condition:
                self.state.operation.update(state='SUCCEEDED', error='')
                self.state.changed()
        except Exception as error:
            LOG.warning('Operation %s failed: %s', kind, error)
            # Reconcile configuration after a failed write without inferring
            # activation success. Old operational generations stay guarded.
            try:
                self.northbound.configuration()
            except Exception:
                pass
            with self.state.condition:
                self.state.operation.update(state='FAILED', error=str(error)[:1000])
                self.state.changed()

    def migrate(self, inputs, current):
        source, target = inputs.get('from'), inputs.get('to')
        snapshot = self.state.snapshot()
        suggestion = next((s for s in snapshot['suggestions'] if s['from'] == source and s['to'] == target), None)
        if (not current or not suggestion or inputs.get('generation') != current.get('generation')
                or inputs.get('alarm_epoch') != suggestion['alarm_epoch']):
            raise ValueError('Migration suggestion changed; review the current alarm and candidate')
        peer = current['right-device'] if source == current['left-device'] else current['left-device']
        # Actual NED reachability checks precede destructive removal.
        self.rest.connect(target)
        self.rest.connect(peer)
        snapshot = self.state.snapshot()
        if (target not in snapshot['candidates'] or not snapshot['northbound']['connected']
                or not snapshot['readiness']['ready']
                or snapshot['temperatures'][source]['alarm_epoch'] != inputs.get('alarm_epoch')
                or snapshot['temperatures'][source]['stale']
                or not snapshot['temperatures'][source]['hot']
                or snapshot['temperatures'][peer]['stale'] or snapshot['temperatures'][peer]['hot']):
            raise ValueError('Temperature or eligibility changed; migration cancelled before removal')
        actual = self.rest.service(config=True)
        if len(actual) != 1 or actual[0].get('generation') != current['generation']:
            raise ValueError('Service changed; migration cancelled before removal')
        self.remove(current)
        left = target if source == current['left-device'] else current['left-device']
        right = target if source == current['right-device'] else current['right-device']
        try:
            self.create(current['name'], left, right, current.get('delivery-mode', 'model'))
        except Exception as error:
            raise RuntimeError('Old service was removed; replacement did not become ACTIVE. '
                               'Inspect the outage and retry or provision again: ' + str(error)) from error

    def temperature(self, device, temperature):
        if device not in DEVICES or type(temperature) not in (int, float) or not math.isfinite(temperature):
            raise ValueError('Choose a lab device and numeric temperature')
        if not 0 <= temperature <= 120 or abs(temperature * 10 - round(temperature * 10)) > 1e-8:
            raise ValueError('Temperature must be 0–120 Celsius with 0.1 resolution')
        self.rest.temperature(device, temperature)

    def close(self):
        self.stop.set()
        with self.state.condition:
            self.state.changed()
        self.northbound.interrupt()
        self.executor.shutdown(wait=True, cancel_futures=True)
        for thread in self.threads:
            thread.join(timeout=20)
        if any(thread.is_alive() for thread in self.threads):
            LOG.error('An OSS worker did not stop within its shutdown budget')
