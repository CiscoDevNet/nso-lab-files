#!/usr/bin/env python3
"""Build the local interceptor/function package from bundled inputs only."""
import argparse
from pathlib import Path
import shutil
import subprocess

from integrity import verify
from lab_env import DEFAULT_RUNTIME, TOOLBOX, environment, make_command, ncs_directory

JARS = ('kafka-clients-4.4.0.jar','slf4j-api-1.7.36.jar','snappy-java-1.1.10.7.jar',
        'lz4-java-1.11.2.jar','zstd-jni-1.5.7-17.jar','jackson-annotations-2.21.jar',
        'jackson-core-2.21.7.jar','jackson-databind-2.21.7.jar')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir',type=Path,default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    args = parser.parse_args()
    verify()
    runtime = args.runtime_dir.resolve()
    if not (runtime / '.nso-telemetry-runtime.json').is_file():
        raise SystemExit('Prepare an owned runtime with setup.py first.')
    if not list((runtime/'packages/ned-telemetry-plugin-api/shared-jar').glob('*.jar')):
        raise SystemExit('Build the bundled telemetry API first.')
    env = environment(runtime,ncs_directory(args.ncs_dir))
    for name in ('lab-temperature-kafka','lab-temperature'):
        target = runtime/'packages'/name
        shutil.copytree(TOOLBOX/'packages'/name,target,dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        if name == 'lab-temperature-kafka':
            private = target/'private-jar'
            private.mkdir(exist_ok=True)
            for jar in JARS:
                shutil.copy2(TOOLBOX/'vendor/kafka/libs'/jar,private/jar)
        subprocess.run([make_command(),'-C',str(target/'src')],env=env,check=True,timeout=90)
        print('Built',name)


if __name__ == '__main__':
    main()
