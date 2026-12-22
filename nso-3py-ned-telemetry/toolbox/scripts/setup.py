#!/usr/bin/env python3
"""Install the prebuilt NED, locked Python packages, protocol bindings and API."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import venv

from integrity import TOOLBOX, verify
from lab_env import DEFAULT_RUNTIME, environment, ncs_directory
from preflight import check
from ned_bundle import install_ned, package_fingerprint, verify_installed_ned
from api_bundle import install_api, verify_installed_api


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    parser.add_argument('--skip-ports', action='store_true', help='Prepare/build only; no readiness claim')
    parser.add_argument('--no-build', action='store_true', help='Install prebuilt packages but skip their final verification helper')
    parser.add_argument('--wheelhouse', type=Path, help='Optional local pip wheel cache for offline development tests')
    args = parser.parse_args()
    runtime = args.runtime_dir.resolve()
    ncs = ncs_directory(args.ncs_dir)
    report = check(runtime, ncs, args.skip_ports)
    if not report['ok']:
        raise SystemExit(json.dumps(report, indent=2))
    manifest = verify()
    runtime.mkdir(parents=True, exist_ok=True)
    marker = runtime / '.nso-telemetry-runtime.json'
    if not marker.exists() and any(runtime.iterdir()):
        raise SystemExit('Refusing a nonempty unmanaged runtime directory. Choose a new directory.')
    if marker.exists() and json.loads(marker.read_text()).get('toolbox') != 'nso-telemetry-lab-toolbox':
        raise SystemExit('Runtime ownership marker is invalid.')
    marker.write_text(json.dumps({'toolbox': 'nso-telemetry-lab-toolbox', 'nso': '6.7.4'}, indent=2) + '\n')
    for directory in ('logs', 'logs/kafka', 'packages', 'python', 'state'):
        (runtime / directory).mkdir(parents=True, exist_ok=True)
    python = runtime / 'venv/bin/python'
    if not python.exists():
        venv.EnvBuilder(with_pip=True).create(runtime / 'venv')
    install = [str(python), '-m', 'pip', 'install', '--disable-pip-version-check', '--require-hashes',
               '-r', str(TOOLBOX / 'requirements.lock')]
    if args.wheelhouse:
        install += ['--no-index', '--find-links', str(args.wheelhouse.resolve())]
    subprocess.run(install, check=True, timeout=300)
    subprocess.run([str(python), '-m', 'pip', 'check'], check=True, timeout=30)
    env = environment(runtime, ncs)
    env.update({name: os.environ[name] for name in ('JAVA_HOME',) if name in os.environ})
    exports = {name: env[name] for name in ('NCS_DIR', 'ANT_HOME', 'NSO_TELEMETRY_RUNTIME_DIR',
                                          'LOG_DIR', 'KAFKA_HEAP_OPTS', 'NED_TELEMETRY_PLUGIN_API_DIR')}
    lines = ['# Generated runtime environment; source after the installed NSO ncsrc.']
    lines += ['export ' + name + '=' + shlex.quote(value) for name, value in exports.items()]
    lines += ['export PATH=' + shlex.quote(os.pathsep.join([str(runtime / 'venv/bin'), str(TOOLBOX / 'vendor/ant/bin'), str(ncs / 'bin')])) + ':"$PATH"',
              'export PYTHONPATH=' + shlex.quote(env['PYTHONPATH']), 'export PYTHONDONTWRITEBYTECODE=1']
    (runtime / 'environment.sh').write_text('\n'.join(lines) + '\n')
    receipts_path = runtime / 'state/package-inputs.json'
    receipts = json.loads(receipts_path.read_text()) if receipts_path.exists() else {}
    for name in ('cisco-iosxr_gnmi', 'ned-telemetry-plugin-api'):
        fingerprint = package_fingerprint(manifest, name)
        target = runtime / 'packages' / name
        if target.exists():
            if receipts.get(name) != fingerprint:
                raise SystemExit(f'Refusing to overwrite existing package {name}; choose a fresh runtime for changed package inputs.')
        else:
            if name == 'cisco-iosxr_gnmi':
                install_ned(target)
            else:
                install_api(target)
            for folder in ('shared-jar', 'private-jar'):
                (target / folder).mkdir(exist_ok=True)
            receipts[name] = fingerprint
            receipts_path.write_text(json.dumps(receipts, indent=2) + '\n')
    verify_installed_ned(runtime/'packages/cisco-iosxr_gnmi')
    verify_installed_api(runtime/'packages/ned-telemetry-plugin-api')
    subprocess.run([str(python), '-m', 'grpc_tools.protoc', '-I' + str(TOOLBOX / 'protocols'),
        '--python_out=' + str(runtime / 'python'), '--grpc_python_out=' + str(runtime / 'python'),
        str(TOOLBOX / 'protocols/gnmi.proto'), str(TOOLBOX / 'protocols/gnmi_ext.proto')], env=env, check=True, timeout=30)
    subprocess.run([str(python), '-c', 'import gnmi_pb2, gnmi_pb2_grpc, gnmi_ext_pb2; print("Protocol bindings import successfully")'],
                   env=env, check=True, timeout=30)
    if not args.no_build:
        subprocess.run([sys.executable, str(TOOLBOX / 'scripts/build_packages.py'),
                        '--runtime-dir', str(runtime), '--ncs-dir', str(ncs)], env=env, check=True)
    (runtime / 'state/setup-result.json').write_text(json.dumps({
        'prepared': True, 'api_build_requested': False, 'api_install': 'prebuilt', 'ned_install': 'prebuilt',
        'compiled_ned_models_present': bool(list((runtime / 'packages/cisco-iosxr_gnmi/load-dir').glob('openconfig-*.fxs'))),
        'note': 'No lab processes started by setup. Run lab.py start; all NED models are already compiled.'}, indent=2) + '\n')
    print('Prepared runtime:', runtime)
    print('Environment:', runtime / 'environment.sh')


if __name__ == '__main__':
    main()
