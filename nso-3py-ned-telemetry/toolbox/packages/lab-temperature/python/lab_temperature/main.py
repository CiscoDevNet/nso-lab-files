"""Synchronous, serialized start/stop with per-device commits and compensation."""
import json
import socket
import threading
import time
import uuid

import ncs
from ncs.application import Application
from ncs.dp import Action
from kafka.admin import KafkaAdminClient

from .contract import DEVICES, OWNER, OWNER_SETTING, PLUGIN, XPATH, owned, period, resource


class Monitor:
    def __init__(self):
        self.lock = threading.RLock()

    @staticmethod
    def subscriptions(root):
        result = []
        for device in root.devices.device:
            for sub in device.telemetry.subscription:
                settings = {str(item.name):str(item.value) for item in sub.setting}
                if owned(str(sub.name), settings):
                    result.append((str(device.name),str(sub.name)))
        return result

    @staticmethod
    def record(state, error='', settings=None, generation=None):
        with ncs.maapi.single_write_trans('admin', 'lab-temperature', db=ncs.OPERATIONAL) as th:
            node = ncs.maagic.get_root(th).lt__lab_temperature.status
            node.state, node.last_error = state, error
            if settings is not None:
                node.interval_seconds, node.broker_port, node.topic = settings
            if generation is not None:
                node.generation = generation
            th.apply()

    def inspect(self):
        with ncs.maapi.single_read_trans('admin','lab-temperature',db=ncs.OPERATIONAL) as th:
            node = ncs.maagic.get_root(th).lt__lab_temperature.status
            result = {'state':str(node.state), 'generation':str(node.generation) if node.generation else None,
                'interval_seconds':str(node.interval_seconds) if node.interval_seconds is not None else None,
                'broker_port':node.broker_port, 'topic':str(node.topic) if node.topic else None,
                'last_error':str(node.last_error or ''), 'devices':{}}
        with ncs.maapi.single_read_trans('admin','lab-temperature') as th:
            root = ncs.maagic.get_root(th)
            subscriptions = self.subscriptions(root)
            result['owned_count'] = len(subscriptions)
            for device, name in subscriptions:
                sub = root.devices.device[device].telemetry.subscription[name]
                result['devices'][device] = {'subscription':name, 'running':sub.status.running.exists(),
                    'failure':str(sub.status.failed.info) if sub.status.failed.exists() else ''}
        return result

    @staticmethod
    def prerequisites(port, topic):
        with ncs.maapi.single_read_trans('admin','lab-temperature') as th:
            root = ncs.maagic.get_root(th)
            for package in ('ned-telemetry-plugin-api', PLUGIN):
                if package not in root.packages.package or not root.packages.package[package].oper_status.up.exists():
                    raise ValueError('Required package is not up: ' + package)
            for name in DEVICES:
                if name not in root.devices.device:
                    raise ValueError('Missing lab device: ' + name)
                device = root.devices.device[name]
                if (str(device.state.admin_state) != 'unlocked' or
                    'cisco-iosxr_gnmi' not in str(device.device_type.generic.ned_id) or
                    not hasattr(device.config, 'oc_platform__components')):
                    raise ValueError('Device/NED is not ready: ' + name)
                reply = device.connect()
                if not reply.result:
                    raise ValueError('Cannot connect ' + name + ': ' + str(reply.info))
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=0.5):
                pass
        except OSError as error:
            raise ValueError(f'Kafka broker is unavailable at 127.0.0.1:{port}') from error
        client = None
        try:
            # This is the same protocol subset auto-detected by the pinned
            # client against the bundled broker. Skip its failed-connect API
            # negotiation path, which can raise a selector error on Python 3.14.
            client = KafkaAdminClient(bootstrap_servers=f'127.0.0.1:{port}',
                api_version=(2,6),request_timeout_ms=2000)
            descriptions = client.describe_topics([topic])
            if not descriptions or any(item['error_code'] != 0 or not item['partitions'] for item in descriptions):
                raise ValueError('Kafka topic is missing or unavailable: ' + topic)
        except Exception as error:
            raise ValueError('Kafka readiness check failed: ' + str(error)) from error
        finally:
            if client is not None:
                client.close()

    @staticmethod
    @ncs.maapi.retry_on_conflict()
    def delete(device, name):
        with ncs.maapi.single_write_trans('admin','lab-temperature') as th:
            root = ncs.maagic.get_root(th)
            subs = root.devices.device[device].telemetry.subscription
            if name in subs:
                sub = subs[name]
                settings = {str(item.name):str(item.value) for item in sub.setting}
                if not owned(name,settings):
                    raise ValueError('Subscription ownership changed: ' + name)
                del subs[name]
            th.apply()

    def cleanup(self):
        with ncs.maapi.single_read_trans('admin','lab-temperature') as th:
            targets = self.subscriptions(ncs.maagic.get_root(th))
        errors = []
        for device, name in targets:
            try:
                self.delete(device,name)
            except Exception as error:
                errors.append(f'{device}: {error}')
        if errors:
            raise RuntimeError('Monitoring cleanup incomplete: ' + '; '.join(errors))
        return len(targets)

    @staticmethod
    @ncs.maapi.retry_on_conflict()
    def create(device, generation, ticks, port, topic):
        with ncs.maapi.single_write_trans('admin','lab-temperature') as th:
            root = ncs.maagic.get_root(th)
            target = root.devices.device[device]
            if str(target.state.admin_state) != 'unlocked':
                raise ValueError('Device became locked during monitoring start: ' + device)
            sub = target.telemetry.subscription.create(resource(generation,device))
            sub.local_user, sub.datastore, sub.xpath = 'admin', 'operational', XPATH
            sub.periodic.create()
            sub.periodic.period = ticks
            for key,value in {'plugin':PLUGIN, 'plugin-params':f'broker-port={port},topic={topic}',
                              'force-raw':'true', OWNER_SETTING:OWNER}.items():
                sub.setting.create(key).value = value
            th.apply()

    def start(self, interval, port, topic):
        ticks = period(interval)
        with self.lock:
            self.prerequisites(port,topic)  # Invalid requests preserve a currently running set.
            previous = self.inspect()
            if (previous['state'] == 'RUNNING' and period(previous['interval_seconds']) == ticks
                    and previous['broker_port'] == port and previous['topic'] == topic
                    and previous['owned_count'] == 4
                    and set(previous['devices']) == set(DEVICES)
                    and all(item['subscription'] == resource(previous['generation'],device)
                            for device,item in previous['devices'].items())
                    and all(item['running'] for item in previous['devices'].values())):
                return previous['generation'],ticks,True
            generation = str(uuid.uuid4())
            self.record('STARTING',settings=(interval,port,topic),generation=generation)
            try:
                self.cleanup()
                for device in DEVICES:
                    self.create(device,generation,ticks,port,topic)
                deadline = time.monotonic() + 10
                running_since = None
                while time.monotonic() < deadline:
                    current = self.inspect()
                    failures = [item['failure'] for item in current['devices'].values() if item['failure']]
                    if failures:
                        raise RuntimeError('NED rejected monitoring: ' + '; '.join(failures))
                    if len(current['devices']) == 4 and all(item['running'] for item in current['devices'].values()):
                        # NSO reports running before the asynchronous gRPC
                        # worker can report an immediate Subscribe rejection.
                        # Include those failures in setup compensation.
                        if running_since is None:
                            running_since = time.monotonic()
                        elif time.monotonic() - running_since >= 1:
                            self.record('RUNNING')
                            return generation,ticks,False
                    else:
                        running_since = None
                    time.sleep(0.05)  # Subscription readiness only; no temperature state reads.
                raise TimeoutError('Four NED monitoring subscriptions did not become running')
            except Exception as error:
                detail = str(error)
                try:
                    self.cleanup()
                except Exception as cleanup_error:
                    detail += '; ' + str(cleanup_error)
                self.record('ERROR',detail)
                raise RuntimeError(detail) from error

    def stop(self):
        with self.lock:
            self.record('STOPPING')
            try:
                removed = self.cleanup()
                self.record('STOPPED')
                return removed
            except Exception as error:
                self.record('ERROR',str(error))
                raise


class Start(Action):
    def init(self, monitor): self.monitor = monitor

    @Action.action
    def cb_action(self,uinfo,name,kp,input,output,trans):
        generation,ticks,reused = self.monitor.start(input.interval_seconds,int(input.broker_port),str(input.topic))
        output.state, output.generation, output.period_centiseconds, output.reused = 'RUNNING',generation,ticks,reused


class Stop(Action):
    def init(self, monitor): self.monitor = monitor

    @Action.action
    def cb_action(self,uinfo,name,kp,input,output,trans):
        output.removed = self.monitor.stop()
        output.state = 'STOPPED'


class Inspect(Action):
    def init(self, monitor): self.monitor = monitor

    @Action.action
    def cb_action(self,uinfo,name,kp,input,output,trans):
        with self.monitor.lock:
            output.json = json.dumps(self.monitor.inspect())


class Main(Application):
    def setup(self):
        self.monitor = Monitor()
        self.register_action('lab-temperature-start',Start,self.monitor)
        self.register_action('lab-temperature-stop',Stop,self.monitor)
        self.register_action('lab-temperature-inspect',Inspect,self.monitor)
