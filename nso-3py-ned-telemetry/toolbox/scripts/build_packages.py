#!/usr/bin/env python3
"""Verify the installed prebuilt NED and telemetry API without compiling Java."""
import argparse
import json
from pathlib import Path

from integrity import verify
from lab_env import DEFAULT_RUNTIME
from ned_bundle import verify_installed_ned
from api_bundle import verify_installed_api


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--ncs-dir')
    args = parser.parse_args()
    verify()
    runtime = args.runtime_dir.resolve()
    if not (runtime / '.nso-telemetry-runtime.json').is_file():
        raise SystemExit('Run setup.py to prepare an owned runtime first.')
    build = verify_installed_ned(runtime/'packages/cisco-iosxr_gnmi')
    api = verify_installed_api(runtime/'packages/ned-telemetry-plugin-api')
    results = {'cisco-iosxr_gnmi': {'install': 'prebuilt', 'verified_artifacts': len(build['artifacts'])},
               'ned-telemetry-plugin-api': {'install': 'prebuilt', 'verified_artifacts': len(api['artifacts'])},
               'compiled_ned_models_present': True}
    (runtime/'state/package-build.json').write_text(json.dumps(results, indent=2) + '\n')
    print('Verified prebuilt NED and telemetry API')


if __name__ == '__main__':
    main()
