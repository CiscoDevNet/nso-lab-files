#!/usr/bin/env python3
"""Stage/build the service against the installed prebuilt NED."""
import argparse
from pathlib import Path
import shutil
import subprocess

from integrity import verify
from lab_env import DEFAULT_RUNTIME, TOOLBOX, environment, make_command, ncs_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    args = parser.parse_args()
    verify()
    runtime = args.runtime_dir.resolve()
    if not (runtime / '.nso-telemetry-runtime.json').is_file():
        raise SystemExit('Prepare an owned runtime with setup.py first.')
    ned = runtime / 'packages/cisco-iosxr_gnmi/load-dir'
    for model in ('openconfig-network-instance', 'openconfig-interfaces', 'openconfig-platform', 'openconfig-routing-policy'):
        if not (ned / (model + '.fxs')).is_file():
            raise SystemExit('Prebuilt NED models are missing; rerun setup in a fresh runtime.')
    target = runtime / 'packages/lab-vpn'
    shutil.copytree(TOOLBOX / 'packages/lab-vpn', target, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    subprocess.run([make_command(), '-C', str(target / 'src')],
                   env=environment(runtime, ncs_directory(args.ncs_dir)), check=True, timeout=60)
    print('Built service package:', target)
    print('The launcher loads this package with the prebuilt NED at startup.')


if __name__ == '__main__':
    main()
