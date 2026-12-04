"""Install and verify the prebuilt Telemetry Plugin API without Java sources."""
import hashlib
import json
from pathlib import Path
import shutil

from lab_env import TOOLBOX

PREBUILT_API = TOOLBOX / 'prebuilt/ned-telemetry-plugin-api'


def install_api(target):
    target = Path(target)
    shutil.copytree(PREBUILT_API, target)
    shutil.copytree(TOOLBOX / 'vendor/packages/ned-telemetry-plugin-api/LICENSES', target / 'LICENSES')
    for folder in ('shared-jar', 'private-jar'):
        (target / folder).mkdir(exist_ok=True)
    verify_installed_api(target)


def verify_installed_api(target):
    target = Path(target)
    build = json.loads((PREBUILT_API / 'BUILD.json').read_text())
    for name, expected in build['artifacts'].items():
        path = target / name
        if (not path.is_file() or path.stat().st_size != expected['size']
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected['sha256']):
            raise ValueError('Installed telemetry API differs from the committed prebuilt package: ' + name
                             + '. Use a fresh runtime or stop and factory-reset this runtime.')
    expected_jars = {name for name in build['artifacts'] if name.endswith('.jar')}
    actual_jars = {path.relative_to(target).as_posix() for folder in ('shared-jar', 'private-jar')
                   for path in (target / folder).glob('*.jar')}
    if expected_jars != actual_jars:
        raise ValueError('Unexpected telemetry API JARs; use a fresh runtime or stop and factory-reset.')
    return build
