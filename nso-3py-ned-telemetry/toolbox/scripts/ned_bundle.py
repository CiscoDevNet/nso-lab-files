"""Install and verify the committed NED build without invoking a compiler."""
import hashlib
import json
from pathlib import Path
import shutil

from lab_env import TOOLBOX

PREBUILT = TOOLBOX/'prebuilt/cisco-iosxr_gnmi'


def package_fingerprint(manifest, name):
    prefixes = ['vendor/packages/' + name + '/']
    if name in ('cisco-iosxr_gnmi', 'ned-telemetry-plugin-api'):
        prefixes.append('prebuilt/' + name + '/')
    files = {p: v for p, v in manifest['files'].items() if any(p.startswith(prefix) for prefix in prefixes)}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def install_ned(target):
    shutil.copytree(TOOLBOX/'vendor/packages/cisco-iosxr_gnmi', target)
    shutil.copytree(PREBUILT, target, dirs_exist_ok=True)
    verify_installed_ned(target)


def verify_installed_ned(target):
    build = json.loads((PREBUILT/'BUILD.json').read_text())
    for name, expected in build['artifacts'].items():
        path = Path(target)/name
        if (not path.is_file() or path.stat().st_size != expected['size']
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected['sha256']):
            raise ValueError('Installed NED differs from the committed prebuilt package: ' + name +
                             '. Use a fresh runtime or stop and factory-reset this runtime.')
    expected_fxs = {name for name in build['artifacts'] if name.startswith('load-dir/')}
    actual_fxs = {str(p.relative_to(target)) for p in (Path(target)/'load-dir').glob('*.fxs')}
    if expected_fxs != actual_fxs:
        raise ValueError('Unexpected compiled NED schemas; stop and factory-reset this runtime.')
    return build
