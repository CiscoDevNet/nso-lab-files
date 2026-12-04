#!/usr/bin/env python3
"""Check learner prerequisites, input integrity, resources and local ports."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile

from integrity import TOOLBOX, verify
from lab_env import DEFAULT_RUNTIME, environment, make_command, ncs_directory


def check(runtime, ncs_dir, skip_ports=False, check_pip=False):
    config = json.loads((TOOLBOX / 'config/lab.json').read_text())
    report = {'checks': {}, 'warnings': [], 'errors': []}
    checks = report['checks']
    try:
        checks['bundle_files'] = len(verify()['files'])
        checks['python'] = platform.python_version()
        if sys.version_info[:2] < tuple(config['python_minimum']):
            raise ValueError('Python 3.12 or newer is required.')
        ncs_dir = ncs_directory(ncs_dir)
        env = environment(runtime, ncs_dir)
        def version(command):
            result = subprocess.run(command, env=env, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=30, check=True)
            return result.stdout.strip()
        checks['nso'] = version([str(ncs_dir / 'bin/ncs'), '--version'])
        if checks['nso'] != config['nso_version']:
            raise ValueError(f'Expected NSO {config["nso_version"]}, got {checks["nso"]}')
        checks['java'] = version(['java', '--version']).splitlines()[0]
        match = re.search(r'(?:openjdk|java) (?:version )?"?(\d+)', checks['java'])
        if not match or int(match[1]) != config['java_major']:
            raise ValueError('Select JDK 21 with JAVA_HOME/PATH before setup.')
        checks['javac'] = version(['javac', '-version'])
        if not re.search(r'javac 21\.', checks['javac']):
            raise ValueError('javac must also come from JDK 21.')
        checks['make'] = version([make_command(), '--version']).splitlines()[0]
        match = re.search(r'GNU Make (\d+)', checks['make'])
        if not match or int(match[1]) < 4:
            raise ValueError('GNU Make 4 or newer is required.')
        checks['ant'] = version([str(TOOLBOX / 'vendor/ant/bin/ant'), '-version'])
        missing = [name for name in ('bash', 'tar', 'readlink', 'sed', 'find', 'grep', 'awk', 'cp', 'ln', 'head', 'xargs')
                   if not shutil.which(name, path=env['PATH'])]
        if missing:
            raise ValueError('Missing standard Linux utilities: ' + ', '.join(missing))
        runtime = Path(runtime).resolve()
        if runtime == TOOLBOX or TOOLBOX in runtime.parents:
            raise ValueError('Runtime directory must be outside the distributable toolbox/.')
        runtime.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=runtime) as probe:
            probe.write(b'writable')
        checks['runtime'] = str(runtime)
        checks['free_disk_gib'] = round(shutil.disk_usage(runtime).free / 2**30, 2)
        if checks['free_disk_gib'] < config['minimum_free_disk_gib']:
            raise ValueError('At least 2 GiB free disk space is required for initial setup.')
        try:
            checks['memory_gib'] = round(os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE') / 2**30, 2)
            if checks['memory_gib'] < config['recommended_memory_gib']:
                report['warnings'].append('Less than 4 GiB RAM; see release/ACCEPTANCE.md for Mac measurements. Linux sizing is unverified.')
        except (ValueError, OSError):
            checks['memory_gib'] = 'not verified'
        checks['platform'] = f'{platform.system()} {platform.machine()}'
        if platform.system() != 'Linux' or platform.machine() != 'x86_64':
            report['warnings'].append('Development host differs from the Linux x86_64 learner environment.')
        checks['ports'] = {}
        if not skip_ports:
            for name, port in config['ports'].items():
                with socket.socket() as listener:
                    try:
                        listener.bind(('127.0.0.1', port))
                        checks['ports'][name] = {'port': port, 'available': True}
                    except PermissionError:
                        raise ValueError('Local port checks are blocked by execution permissions; retry with permission or --skip-ports for build-only checks.')
                    except OSError as exc:
                        checks['ports'][name] = {'port': port, 'available': False}
                        report['errors'].append(f'{name} port {port} is unavailable: {exc.strerror}')
        else:
            report['warnings'].append('Port availability not verified (--skip-ports).')
        if check_pip:
            result = subprocess.run([sys.executable, '-m', 'pip', 'index', 'versions', 'pip',
                '--disable-pip-version-check', '--retries', '0', '--timeout', '10'],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
            checks['pip_index_reachable'] = result.returncode == 0
            if result.returncode:
                report['errors'].append('Configured pip index is unreachable; setup needs Python wheel access.')
        else:
            checks['pip_index_reachable'] = 'not checked; setup verifies this by installing locked wheels'
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        report['errors'].append(str(exc))
    report['ok'] = not report['errors']
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    parser.add_argument('--skip-ports', action='store_true', help='Build-only check; do not claim runtime readiness')
    parser.add_argument('--check-pip', action='store_true')
    args = parser.parse_args()
    report = check(args.runtime_dir, args.ncs_dir, args.skip_ports, args.check_pip)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report['ok'] else 1)


if __name__ == '__main__':
    main()
