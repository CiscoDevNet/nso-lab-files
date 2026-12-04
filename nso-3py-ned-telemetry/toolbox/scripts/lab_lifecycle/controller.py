"""Prebuilt-NED lab orchestration. Sources are immutable; all state is runtime owned."""
import base64
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from xml.etree import ElementTree as ET

from integrity import verify
from lab_env import TOOLBOX, environment, ncs_directory
from ned_bundle import install_ned, package_fingerprint
from api_bundle import install_api
from .support import COMPONENTS, descendants, identity, owned, read, remove, run, stop_group, supervised, tagged, write

BASE_PACKAGES = ('cisco-iosxr_gnmi', 'ned-telemetry-plugin-api', 'lab-temperature-kafka', 'lab-temperature', 'lab-vpn')
MODELS = ('openconfig-network-instance', 'openconfig-platform', 'openconfig-interfaces', 'openconfig-routing-policy')
DEVICES = ('xr-1', 'xr-2', 'xr-3', 'xr-4')
TOPIC = 'nso-lab-temperature'
MARKER = '.nso-telemetry-runtime.json'


def validate_runtime(runtime):
    if runtime == TOOLBOX.parent or runtime == Path('/') or runtime == Path.home() or runtime.is_relative_to(TOOLBOX):
        raise ValueError('Choose a dedicated runtime outside toolbox/, not a source/home/root directory')
    if runtime.exists() and any(runtime.iterdir()):
        if (runtime/MARKER).is_symlink():
            raise ValueError('Runtime ownership marker must not be a symlink')
        if read(runtime/MARKER, {}).get('toolbox') != 'nso-telemetry-lab-toolbox':
            raise ValueError('Refusing a nonempty unmanaged runtime: ' + str(runtime))
    for name in ('state', 'logs', 'packages', 'nso', 'venv'):
        child = runtime/name
        if child.is_symlink() or not child.resolve().is_relative_to(runtime):
            raise ValueError('Runtime directory escapes through a symlink: ' + str(child))


class Lab:
    def __init__(self, runtime, ncs=None, offset=None):
        self.runtime = runtime
        self.path = runtime/'state/lifecycle.json'
        self.owner_path = runtime/'state/lifecycle-owner.json'
        self.saved = read(self.path, {})
        owner = read(self.owner_path, {})
        if owner and owner.get('runtime') != str(runtime):
            raise ValueError('Runtime was moved; stop it at its original path before preparing a new runtime')
        self.owner = owner.get('uuid')
        self.ncs = ncs_directory(ncs or self.saved.get('ncs_dir'))
        self.ports = dict(self.saved.get('ports') or json.loads((TOOLBOX/'config/lab.json').read_text())['ports'])
        self.oss_host = self.saved.get('oss_host','127.0.0.1')
        if offset is not None:
            requested = {name: port + offset for name,port in json.loads((TOOLBOX/'config/lab.json').read_text())['ports'].items()}
            if any(not 1024 <= port <= 65535 for port in requested.values()) or len(set(requested.values())) != len(requested):
                raise ValueError('Port offset must leave distinct unprivileged ports below 65536')
            if requested != self.ports and (runtime/'nso').exists():
                raise ValueError('Reset the stopped runtime before changing its port offset')
            self.ports = requested
        self.env = environment(runtime, self.ncs)
        self.env['NCS_IPC_PORT'] = str(self.ports['nso_ipc'])
        self.env['NCS_IPC_ADDR'] = '127.0.0.1'
        self.env['NSO_TELEMETRY_OWNER_UUID'] = self.owner or ''
        self.pending = runtime/'state/resume.json'
        self._rest = None
        sys.path.insert(0, str(TOOLBOX/'oss'))

    def initialize(self):
        if read(self.runtime/MARKER, {}).get('toolbox') != 'nso-telemetry-lab-toolbox':
            raise ValueError('Run lab.py setup --runtime-dir ' + str(self.runtime) + ' first')
        if not self.owner:
            self.owner = str(uuid.uuid4())
            write(self.owner_path, {'uuid': self.owner, 'runtime': str(self.runtime)})
            self.env['NSO_TELEMETRY_OWNER_UUID'] = self.owner
        for folder in ('logs', 'state/processes'):
            (self.runtime/folder).mkdir(parents=True, exist_ok=True)
        self.save(self.saved.get('stage', 'STOPPED'))
        # setup.py writes dependency exports; keep lifecycle-specific ports in
        # the same shell file so learner CLI commands cannot hit another NSO.
        path = self.runtime/'environment.sh'
        existing = path.read_text() if path.exists() else ''
        existing = existing.split('# Lifecycle connection settings\n', 1)[0]
        existing += '# Lifecycle connection settings\nexport NCS_IPC_PORT=' + str(self.ports['nso_ipc']) + '\nexport NCS_IPC_ADDR=127.0.0.1\n'
        java = self.env.get('JAVA_HOME') or self.saved.get('java_home')
        if java:
            self.env['JAVA_HOME'] = java
            self.env['PATH'] = str(Path(java)/'bin') + os.pathsep + self.env['PATH']
            self.saved['java_home'] = java
            existing += 'export JAVA_HOME=' + shlex.quote(java) + '\nexport PATH=' + shlex.quote(str(Path(java)/'bin')) + ':"$PATH"\n'
        path.write_text(existing)
        self.save(self.saved.get('stage','STOPPED'))

    def save(self, stage, error=''):
        self.saved.update(stage=stage, error=error, runtime=str(self.runtime), owner=self.owner,
            ncs_dir=str(self.ncs), ports=self.ports, oss_host=self.oss_host, updated_ns=time.time_ns())
        write(self.path, self.saved)

    def configure_web(self, host=None, oss_port=None, nso_http_port=None):
        # Changing HTTP endpoints needs a stopped lab, not deletion of its CDB.
        if any(self.active(name) for name in COMPONENTS) or (self.owner and descendants(self.owner,None,self.ncs)):
            raise ValueError('Run lab.py stop before changing web listener settings')
        host = self.oss_host if host is None else host
        if host not in ('127.0.0.1','0.0.0.0'):
            raise ValueError('OSS host must be 127.0.0.1 or 0.0.0.0')
        ports = dict(self.ports)
        for name,value in (('oss',oss_port),('nso_http',nso_http_port)):
            if value is not None: ports[name] = value
        if (any(type(port) is not int or not 1024 <= port <= 65535 for port in ports.values())
                or len(set(ports.values())) != len(ports)):
            raise ValueError('Ports must be distinct integers from 1024 to 65535; OSS and NSO need separate ports')
        if read(self.runtime/MARKER,{}).get('toolbox') != 'nso-telemetry-lab-toolbox':
            raise ValueError('Run lab.py setup before configuring this runtime')
        self.ports, self.oss_host = ports, host
        self.initialize()
        return self.status()

    @property
    def rest(self):
        if self._rest is None:
            sys.path.insert(0, str(TOOLBOX/'oss'))
            from lab_oss.restconf import Restconf
            self._rest = Restconf('http://localhost:' + str(self.ports['nso_http']),
                os.environ.get('NSO_USER','admin'), os.environ.get('NSO_PASSWORD','admin'),
                'http://127.0.0.1:' + str(self.ports['simulator_control']))
        return self._rest

    def receipt(self, name):
        return self.runtime/'state/processes'/(name+'.json')

    def active(self, name):
        return bool(self.owner and owned(read(self.receipt(name)), self.owner, name))

    def model_files(self):
        return all((self.runtime/'packages/cisco-iosxr_gnmi/load-dir'/(name+'.fxs')).is_file() for name in MODELS)

    def helper(self, script, timeout=300):
        run([str(self.runtime/'venv/bin/python'), str(TOOLBOX/'scripts'/script),
             '--runtime-dir',str(self.runtime),'--ncs-dir',str(self.ncs)],
            self.env, self.runtime, self.runtime/'logs/lifecycle-build.log', timeout)

    def free_ports(self):
        for name,port in self.ports.items():
            with socket.socket() as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    listener.bind((self.oss_host if name=='oss' else '127.0.0.1',port))
                except OSError as error:
                    raise RuntimeError(f'{name} port {port} is occupied; its process was left unchanged') from error

    def launch(self, name, command, cwd=None):
        if self.active(name):
            return
        launch = str(uuid.uuid4())
        write(self.receipt(name), {'owner':self.owner,'component':name,'launch':launch,
                                  'phase':'launching','command':command})
        env = dict(self.env, NSO_TELEMETRY_COMPONENT=name)
        wrapper = [str(self.runtime/'venv/bin/python'),str(TOOLBOX/'scripts/lab_process.py'),
            '--runtime-dir',str(self.runtime),'--owner',self.owner,'--component',name,
            '--launch',launch,'--cwd',str(cwd or self.runtime),'--',*command]
        process = subprocess.Popen(wrapper,env=env,cwd=self.runtime,stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            self.wait(lambda: self.active(name), 20, name+' wrapper identity')
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, 15)
                process.wait(timeout=5)
            raise

    def wait(self, predicate, timeout, description):
        deadline, last = time.monotonic()+timeout, ''
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value: return value
            except (OSError, ValueError, RuntimeError) as error:
                last = str(error)
            time.sleep(0.2)
        raise TimeoutError(description + ' did not become ready. ' + last + '\nInspect '+str(self.runtime/'logs'))

    def http(self, path='/api/state', method='GET', body=None):
        import requests
        result = requests.request(method, 'http://localhost:'+str(self.ports['oss'])+path,
            json=body, timeout=(2,3))
        result.raise_for_status()
        return result.json()

    def json_get(self, url):
        import requests
        response = requests.get(url, timeout=(1,2))
        response.raise_for_status()
        return response.json()

    def packages(self):
        from lab_oss.restconf import member
        body = self.rest.get('/data/tailf-ncs:packages')
        return {p['name']: 'up' in p.get('oper-status',{}) for p in member(body,'packages',{}).get('package',[])}

    def package_ready(self, full):
        packages = self.packages()
        expected = {'ned-telemetry-plugin-api','lab-temperature-kafka','lab-temperature'}
        if full: expected.add('lab-vpn')
        return (expected <= packages.keys() and all(packages[name] for name in expected)
                and any(name.startswith('cisco-iosxr_gnmi') and up for name,up in packages.items()))

    def schemas_loaded(self):
        try:
            for name in DEVICES:
                for node in ('openconfig-platform:components','openconfig-network-instance:network-instances'):
                    self.rest.request('OPTIONS','/data/tailf-ncs:devices/device='+name+'/config/'+node)
            return True
        except RuntimeError:
            return False

    def reload_service(self):
        from lab_oss.restconf import member
        response = self.rest.request('POST','/operations/tailf-ncs:packages/reload',
            json={'input':{}},timeout=(3,90))
        result = member(response.json(),'output',{}) if response.content else {}
        if any(not entry.get('result') for entry in result.get('reload-result',[])):
            raise RuntimeError('Package reload failed: '+json.dumps(result))
        self.wait(lambda:self.package_ready(True),60,'NSO service package')

    def prepare_nso(self):
        root = self.runtime/'nso'
        if not root.exists():
            staging = self.runtime/'state/nso-staging'
            remove(self.runtime,staging)
            command = [str(self.ncs/'bin/ncs-setup'),'--no-netsim','--dest',str(staging)]
            for name in BASE_PACKAGES:
                command += ['--package',str(self.runtime/'packages'/name)]
            run(command,self.env,self.runtime,self.runtime/'logs/ncs-setup.log',30)
            config = staging/'ncs.conf'
            tree = ET.parse(config)
            namespace = 'http://tail-f.com/yang/tailf-ncs-config'
            ns = {'n':namespace}
            load = tree.find('n:load-path',ns)
            for directory in list(load):
                if directory.text == '${NCS_DIR}/etc/ncs/snmp': load.remove(directory)
            for path,value in [('n:webui/n:transport/n:tcp/n:ip','127.0.0.1'),
                ('n:webui/n:transport/n:tcp/n:port',str(self.ports['nso_http'])),
                ('n:cli/n:ssh/n:enabled','false'),('n:netconf-north-bound/n:enabled','false')]:
                tree.find(path,ns).text = value
            ipc = ET.SubElement(tree.getroot(),'{'+namespace+'}ncs-ipc-address')
            ET.SubElement(ipc,'{'+namespace+'}ip').text = '127.0.0.1'
            ET.SubElement(ipc,'{'+namespace+'}port').text = str(self.ports['nso_ipc'])
            ET.register_namespace('',namespace)
            tree.write(config)
            staging.rename(root)
        # A stopped runtime can change HTTP ports without resetting databases.
        # Reconcile the saved internal endpoint before starting its NSO daemon.
        self.configure_nso_http(root/'ncs.conf')
        for name in BASE_PACKAGES:
            link, target = root/'packages'/name, self.runtime/'packages'/name
            if link.exists() or link.is_symlink():
                if link.resolve() != target:
                    raise ValueError('Package path is not owned by this runtime: '+str(link))
            else:
                link.symlink_to(target,target_is_directory=True)

    def configure_nso_http(self, path):
        if path.is_symlink(): raise ValueError('NSO configuration must not be a symlink')
        namespace = 'http://tail-f.com/yang/tailf-ncs-config'
        ns = {'n':namespace}
        tree = ET.parse(path)
        for node,value in [('n:webui/n:transport/n:tcp/n:ip','127.0.0.1'),
                           ('n:webui/n:transport/n:tcp/n:port',str(self.ports['nso_http']))]:
            element = tree.find(node,ns)
            if element is None: raise ValueError('NSO HTTP listener configuration is missing: '+node)
            element.text = value
        ET.register_namespace('',namespace)
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as output:
            temporary = Path(output.name)
            try:
                tree.write(output,encoding='utf-8',xml_declaration=True)
                output.flush()
                os.fsync(output.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        os.replace(temporary,path)

    def register_devices(self):
        from lab_oss.restconf import member
        body = self.rest.get('/data/tailf-ncs:devices?content=config')
        existing = {d['name']:d for d in member(body,'devices',{}).get('device',[])}
        additions = []
        for index,name in enumerate(DEVICES,1):
            if name in existing:
                if existing[name].get('address') != '127.0.0.1' or existing[name].get('port') != self.ports['xr_'+str(index)]:
                    raise ValueError('Lab device endpoint was changed: '+name+'; restore it or reset this lab')
                continue
            additions.append({'name':name,'address':'127.0.0.1','port':self.ports['xr_'+str(index)],
                'authgroup':'lab-simulator','state':{'admin-state':'unlocked'},
                'device-type':{'generic':{'ned-id':'cisco-iosxr_gnmi-gen-1.1:cisco-iosxr_gnmi-gen-1.1'}},
                'ned-settings':{'tailf-ned-cisco-iosxr_gnmi-meta:cisco-iosxr_gnmi':{
                    'connection':{'tls':{'enable':False}},
                    'gnmi':{'path':{'tag-format':'rfc7951-style','key-format':'rfc7951-style'}},
                    'general':{'config':{'trans-id-method':'custom'}}}}})
        if additions:
            self.rest.request('PATCH','/data',json={'tailf-ncs:devices':{
                'authgroups':{'group':[{'name':'lab-simulator','default-map':{
                    'remote-name':'admin','remote-password':'admin'}}]},'device':additions}})
        for name in DEVICES: self.rest.connect(name)

    def prepare_kafka(self):
        folder = self.runtime/'state/kafka'
        folder.mkdir(parents=True,exist_ok=True)
        config = folder/'server.properties'
        changes = {'controller.quorum.bootstrap.servers':'127.0.0.1:'+str(self.ports['kafka_controller']),
            'listeners':f'PLAINTEXT://127.0.0.1:{self.ports["kafka"]},CONTROLLER://127.0.0.1:{self.ports["kafka_controller"]}',
            'advertised.listeners':f'PLAINTEXT://127.0.0.1:{self.ports["kafka"]},CONTROLLER://127.0.0.1:{self.ports["kafka_controller"]}',
            'log.dirs':str(folder/'data'),'log.message.timestamp.type':'CreateTime','auto.create.topics.enable':'false'}
        lines = [line for line in (TOOLBOX/'vendor/kafka/config/server.properties').read_text().splitlines()
                 if line.split('=',1)[0] not in changes]
        config.write_text('\n'.join(lines+[k+'='+v for k,v in changes.items()])+'\n')
        if not (folder/'data/meta.properties').exists():
            cluster = read(folder/'cluster.json') or {'id':None}
            if not cluster['id']:
                # Kafka Uuid is a 128-bit value encoded as unpadded URL-safe
                # Base64. Avoid a second cold JVM just to generate randomness.
                cluster['id'] = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode().rstrip('=')
                write(folder/'cluster.json',cluster)
            run([str(TOOLBOX/'vendor/kafka/bin/kafka-storage.sh'),'format','--standalone','--cluster-id='+cluster['id'],
                '-c',str(config)],self.env,self.runtime,self.runtime/'logs/kafka-format.log',45)
        return config

    def kafka_ready(self):
        from kafka.admin import KafkaAdminClient
        try:
            client = KafkaAdminClient(bootstrap_servers='127.0.0.1:'+str(self.ports['kafka']),
                api_version=(2,6),request_timeout_ms=1000)
            client.close()
            return True
        except Exception:
            return False

    def capture(self):
        result = dict(read(self.pending, {}) or {})
        if not result.get('pending'): result = {'service':None,'monitoring':None}
        services = self.rest.service(config=True)
        if services:
            result['service'] = {key:value for key,value in services[0].items() if key in
                ('name','left-device','right-device','delivery-mode','activation-timeout')}
        monitor = self.rest.monitor('inspect')
        if monitor['state'] == 'RUNNING' or monitor.get('owned_count',0) > 0:
            result['monitoring'] = {'interval-seconds':monitor['interval_seconds'] or '3',
                'broker-port':monitor['broker_port'] or self.ports['kafka'],'topic':monitor['topic'] or TOPIC}
        result['pending'] = True
        write(self.pending,result)
        return result

    def quiesce(self):
        self.rest.monitor('stop')
        for service in self.rest.service(config=True):
            self.rest.delete(service['name'])
            self.rest.wait_removed(service['generation'],DEVICES,__import__('threading').Event())

    def launch_oss(self):
        self.launch('oss',[str(self.runtime/'venv/bin/python'),str(TOOLBOX/'scripts/run_oss.py'),
            '--runtime-dir',str(self.runtime),'--host',self.oss_host,'--port',str(self.ports['oss']),
            '--nso-url','http://localhost:'+str(self.ports['nso_http']),
            '--simulator-url','http://127.0.0.1:'+str(self.ports['simulator_control']),
            '--broker-port',str(self.ports['kafka'])])
        self.wait(lambda:self.http(),15,'OSS HTTP')

    def restore(self, desired):
        if desired.get('monitoring'):
            self.rest.monitor('start',desired['monitoring'])
        if desired.get('service'):
            service = desired['service']
            self.rest.request('POST','/data/lab-vpn:lab-vpn',json={'lab-vpn:vpn':[service]})
            def active():
                state = self.http()
                current = state['service']
                if current and current['state']=='FAILED':
                    raise ValueError('Restored service failed: '+current.get('failure',''))
                return current and current['state']=='ACTIVE' and current['source']=='YANG-PUSH'
            self.wait(active,int(service.get('activation-timeout',30))+5,'Fresh service telemetry confirmation')
        # Direct configuration restore does not itself update the OSS monitor
        # lifecycle cache. Reconcile it now, rather than returning READY while
        # the next periodic readiness check is still several seconds away.
        identity = self.http('/api/operations','POST',{'kind':'refresh'})['operation_id']
        def refreshed():
            operation = self.http()['operation']
            if operation['id'] != identity or operation['state']=='RUNNING': return False
            if operation['state']!='SUCCEEDED': raise ValueError(operation['error'])
            return True
        self.wait(refreshed,25,'OSS lifecycle reconciliation')
        write(self.pending,dict(desired,pending=False))

    def stop(self, preserve=True):
        self.initialize()
        previous = self.saved.get('stage')
        any_live = any(self.active(name) for name in COMPONENTS) or bool(descendants(self.owner,None,self.ncs))
        if not any_live:
            self.save('STOPPED',self.saved.get('error','') if previous=='ERROR' else '')
            return []
        self.save('STOPPING')
        errors = []
        try:
            stop_group(read(self.receipt('oss')),self.owner,'oss')
        except Exception as error:
            errors.append(str(error))
        if self.active('nso'):
            try:
                if preserve: self.capture()
                self.quiesce()
            except Exception as error:
                errors.append('NSO resource cleanup pending recovery: '+str(error))
            # SIGTERM alone can leave NSO licensing/Java sidecars in their own
            # sessions. Use the verified control endpoint for graceful stop,
            # after checking that its reported daemon PID is our exact child.
            try:
                log=self.runtime/'logs/ncs-control-status.log'
                offset=log.stat().st_size if log.exists() else 0
                run([str(self.ncs/'bin/ncs'),'--status'],self.env,self.runtime/'nso',log,10)
                with log.open('rb') as stream:
                    stream.seek(offset); output=stream.read().decode(errors='replace')
                matches=re.findall(r'^daemon pid:\s*(\d+)\s*$',output,re.M)
                receipt=read(self.receipt('nso'),{})
                daemon=identity(int(matches[-1])) if matches else None
                if (daemon and daemon['pid']==receipt.get('child_pid') and daemon['started']==receipt.get('child_started')
                        and tagged(daemon['pid'],self.owner,'nso')):
                    run([str(self.ncs/'bin/ncs'),'--stop'],self.env,self.runtime/'nso',self.runtime/'logs/ncs-control-stop.log',40)
            except Exception as error:
                errors.append('NSO control stop fallback: '+str(error))
        for name in ('nso','kafka','simulator'):
            try:
                stop_group(read(self.receipt(name)),self.owner,name)
            except Exception as error:
                errors.append(str(error))
        # Also remove nonce-verified children that started separate sessions.
        # This works after the main daemon or supervisor was killed already.
        for record in descendants(self.owner,None,self.ncs):
            try:stop_group(record,self.owner,record['component'],5)
            except Exception as error:errors.append(str(error))
        self.save('STOPPED', '; '.join(errors))
        return errors

    def start(self):
        self.initialize()
        if all(self.active(name) and supervised(read(self.receipt(name)),self.owner,name) for name in COMPONENTS) and self.saved.get('stage') == 'READY':
            self.wait(lambda:self.http(),10,'Existing OSS')
            return self.status()
        # Recover partial startup/crashed components using their own receipts;
        # never use a name match or a bare saved PID to stop a process.
        if any(self.active(name) for name in COMPONENTS) or descendants(self.owner,None,self.ncs): self.stop()
        self.free_ports()
        self.save('STARTING')
        try:
            self.helper('build_packages.py')
            self.helper('build_monitoring.py',120)
            self.helper('build_service.py',90)
            self.prepare_nso()
            kafka = self.prepare_kafka()
            self.launch('simulator',[str(self.runtime/'venv/bin/python'),str(TOOLBOX/'scripts/run_simulator.py'),
                '--runtime-dir',str(self.runtime),'--base-port',str(self.ports['xr_1']),
                '--control-port',str(self.ports['simulator_control'])])
            self.wait(lambda:self.json_get('http://127.0.0.1:'+str(self.ports['simulator_control'])+'/health'),15,'Simulator')
            self.launch('kafka',[str(TOOLBOX/'vendor/kafka/bin/kafka-server-start.sh'),str(kafka)])
            self.wait(self.kafka_ready,45,'Kafka broker')
            run([str(TOOLBOX/'vendor/kafka/bin/kafka-topics.sh'),'--bootstrap-server','127.0.0.1:'+str(self.ports['kafka']),
                '--create','--if-not-exists','--topic',TOPIC,'--partitions','1','--replication-factor','1'],
                self.env,self.runtime,self.runtime/'logs/kafka-topic.log',30)
            self.launch('nso',[str(self.ncs/'bin/ncs'),'--foreground'],self.runtime/'nso')
            self.wait(lambda:self.package_ready(True),60,'All five NSO packages')
            self.register_devices()
            desired = self.capture()
            self.quiesce()
            if not self.schemas_loaded():
                raise RuntimeError('Prebuilt NED schemas are not mounted; stop and factory-reset this runtime or use a fresh runtime.')
            for name in DEVICES:
                result = self.rest.action('/tailf-ncs:devices/device='+name+'/sync-from')
                if not result.get('result'): raise RuntimeError('Device sync failed: '+name+': '+str(result))
            self.launch_oss()
            self.wait(lambda:(s:=self.http())['readiness']['ready'] and s['northbound']['connected'],25,'OSS/NED readiness')
            self.restore(desired)
            self.save('READY')
            return self.status()
        except BaseException as error:
            self.stop()
            self.save('ERROR',str(error))
            raise

    def complete(self):
        """Compatibility alias for older launch commands; start now completes setup."""
        self.initialize()
        if not all(self.active(name) for name in COMPONENTS):
            raise ValueError('Run lab.py start; the prebuilt NED needs no manual completion step')
        if not (self.model_files() and self.schemas_loaded() and self.package_ready(True)):
            raise ValueError('Prebuilt packages are not ready; stop and factory-reset this runtime or use a fresh runtime')
        return self.status()

    def reset(self, factory=False):
        self.initialize()
        self.stop(preserve=False)
        if any(self.active(name) for name in COMPONENTS):
            raise RuntimeError('Reset refused while an owned component is still running')
        self.free_ports()  # Also protect an unverified process using this runtime's ports.
        for name in ('nso','state/nso-staging','state/simulator','state/kafka','state/resume.json','state/processes'):
            remove(self.runtime,self.runtime/name)
        if factory:
            for name in ('cisco-iosxr_gnmi','ned-telemetry-plugin-api','lab-vpn'):
                remove(self.runtime,self.runtime/'packages'/name)
            install_ned(self.runtime/'packages/cisco-iosxr_gnmi')
            install_api(self.runtime/'packages/ned-telemetry-plugin-api')
            receipts = read(self.runtime/'state/package-inputs.json', {})
            manifest = verify()
            for name in ('cisco-iosxr_gnmi','ned-telemetry-plugin-api'):
                receipts[name] = package_fingerprint(manifest, name)
            write(self.runtime/'state/package-inputs.json', receipts)
        self.save('STOPPED')
        return self.status()

    def status(self):
        components = {}
        sidecars=descendants(self.owner,None,self.ncs) if self.owner else []
        for name in COMPONENTS:
            record = read(self.receipt(name),{})
            live = self.active(name)
            extra=[r for r in sidecars if r['component']==name]
            components[name] = {'owned_running':live or bool(extra),'owned_groups':sorted({r['pgid'] for r in extra}),
                'supervisor_running':supervised(record,self.owner,name) if self.owner else False,
                'pid':record.get('pid'),'child_pid':record.get('child_pid'),
                'last_phase':record.get('phase','not started'),'log':str(self.runtime/'logs'/(name+'.log'))}
        count = sum(c['owned_running'] for c in components.values())
        stage = self.saved.get('stage','STOPPED')
        if count not in (0,4) or (count==0 and stage in ('READY','BOOTSTRAP')) or (count and not all(c['supervisor_running'] for c in components.values())):
            stage='DEGRADED'
        result = {'stage':stage,'error':self.saved.get('error',''),'runtime':str(self.runtime),
            'ports':self.ports,'oss_host':self.oss_host,'url':'http://localhost:'+str(self.ports['oss'])+'/',
            'models_compiled_on_disk':self.model_files(),'components':components,
            'resume_pending':bool(read(self.pending,{}).get('pending'))}
        if components['oss']['owned_running']:
            try:
                state = self.http()
                result.update(readiness=state['readiness'],monitoring=state['monitoring'],
                    northbound=state['northbound'],service=None if not state['service'] else
                    {k:state['service'].get(k) for k in ('name','generation','state','left-device','right-device','delivery-mode','failure')})
                if stage=='READY' and not(state['readiness']['ready'] and state['northbound']['connected']): result['stage']='DEGRADED'
            except Exception as error:
                result.update(stage='DEGRADED',error='OSS readiness unavailable: '+str(error))
        return result
