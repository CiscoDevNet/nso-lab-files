#!/usr/bin/env python3
"""Prepare and operate one owned NSO telemetry lab runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

from integrity import verify
from lab_env import DEFAULT_RUNTIME, TOOLBOX, environment, ncs_directory
from lab_lifecycle.controller import Lab, MARKER, validate_runtime
from lab_lifecycle.support import locked, read, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('setup','configure-web','start','complete','status','stop','reset','factory-reset','cli','logs'))
    parser.add_argument('--runtime-dir',type=Path,default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    parser.add_argument('--port-offset',type=int,help='Add to all default ports; saved per runtime. Reset before changing.')
    parser.add_argument('--oss-host',choices=('127.0.0.1','0.0.0.0'),help='Saved OSS listen address; setup/configure-web only')
    parser.add_argument('--oss-port',type=int,help='Saved OSS port; setup/configure-web only')
    parser.add_argument('--nso-http-port',type=int,help='Saved internal NSO HTTP port; setup/configure-web only')
    parser.add_argument('--wheelhouse',type=Path,help='Optional pip wheel cache, setup only')
    parser.add_argument('--component',choices=('simulator','kafka','nso','oss'),default='oss',help='logs component')
    parser.add_argument('--lines',type=int,default=50,help='logs tail lines (1..500)')
    args = parser.parse_args()
    web = {'host':args.oss_host,'oss_port':args.oss_port,'nso_http_port':args.nso_http_port}
    web_requested = any(value is not None for value in web.values())
    if web_requested and args.command not in ('setup','configure-web'):
        parser.error('Web listener options are saved by setup or configure-web; stop the runtime before changing them')
    if args.command == 'configure-web' and not web_requested:
        parser.error('configure-web needs --oss-host, --oss-port or --nso-http-port')
    runtime = args.runtime_dir.resolve()
    validate_runtime(runtime)
    if args.command not in ('setup','logs') and (runtime/'venv/bin/python').exists():
        if Path(sys.prefix).resolve() != (runtime/'venv').resolve():
            python = runtime/'venv/bin/python'
            os.execv(str(python),[str(python),str(Path(__file__).resolve()),*sys.argv[1:]])
    if args.command == 'status' and not (runtime/MARKER).exists():
        print(json.dumps({'stage':'NOT_PREPARED','runtime':str(runtime),'next':'Run lab.py setup'},indent=2))
        return
    if args.command == 'logs':
        if not 1 <= args.lines <= 500: raise ValueError('Choose 1..500 log lines')
        path = runtime/'logs'/(args.component+'.log')
        with path.open('rb') as stream:
            stream.seek(max(0,path.stat().st_size-262144))
            print('\n'.join(stream.read().decode(errors='replace').splitlines()[-args.lines:]))
        return
    if args.command in ('setup','configure-web','start','complete','factory-reset'): verify()
    if args.command == 'status':
        print(json.dumps(Lab(runtime,args.ncs_dir,args.port_offset).status(),indent=2))
        return
    if args.command == 'cli':
        lab = Lab(runtime,args.ncs_dir,args.port_offset)
        if not lab.active('nso'): raise ValueError('This runtime has no owned NSO process; run start first')
        result = subprocess.run([str(lab.ncs/'bin/ncs_cli'),'-C','-u',os.environ.get('NSO_USER','admin')],
            env=lab.env,cwd=runtime/'nso')
        raise SystemExit(result.returncode)
    def interrupted(_signum,_frame):
        raise InterruptedError('Lifecycle command interrupted; owned startup is recoverable on the next start')
    signal.signal(signal.SIGTERM,interrupted)
    with locked(runtime):
        if args.command == 'setup':
            ncs = ncs_directory(args.ncs_dir)
            if (runtime/MARKER).exists():
                existing = Lab(runtime,str(ncs),args.port_offset)
                if any(existing.active(name) for name in ('simulator','kafka','nso','oss')):
                    if web_requested: raise ValueError('Run lab.py stop before changing web listener settings')
                    print(json.dumps({'prepared':True,'runtime':str(runtime),'reused_running_runtime':True},indent=2))
                    return
            digest = hashlib.sha256(str(runtime).encode()).hexdigest()[:20]
            log = runtime.parent/('.nso-telemetry-'+digest+'.setup.log')
            command = [sys.executable,str(TOOLBOX/'scripts/setup.py'),'--runtime-dir',str(runtime),
                '--ncs-dir',str(ncs),'--skip-ports']
            if args.wheelhouse: command += ['--wheelhouse',str(args.wheelhouse.resolve())]
            run(command,environment(runtime,ncs),runtime.parent,log,600)
            shutil.copyfile(log,runtime/'logs/setup.log')
            lab = Lab(runtime,str(ncs),args.port_offset)
            lab.initialize()
            if web_requested: lab.configure_web(**web)
            print(json.dumps({'prepared':True,'runtime':str(runtime),'next':'Run lab.py start',
                              'ports_checked':False,'log':str(runtime/'logs/setup.log')},indent=2))
        else:
            lab = Lab(runtime,args.ncs_dir,args.port_offset)
            if args.command == 'configure-web': result = lab.configure_web(**web)
            elif args.command == 'start': result = lab.start()
            elif args.command == 'complete': result = lab.complete()
            elif args.command == 'stop':
                errors = lab.stop()
                result = lab.status()
                if errors: result['cleanup_warnings'] = errors
            else: result = lab.reset(factory=args.command=='factory-reset')
            print(json.dumps(result,indent=2),flush=True)
            if args.command == 'start' and result.get('stage') == 'READY':
                url = os.environ.get('DEVENV_APP_URL','').strip() or result['url']
                print('\nAll started successfully.',file=sys.stderr)
                print('Now click on this link to access the WebUI: '+url,file=sys.stderr)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print(json.dumps({'error':str(error) or 'Interrupted','command':' '.join(sys.argv[1:])}),file=sys.stderr)
        raise SystemExit(1)
