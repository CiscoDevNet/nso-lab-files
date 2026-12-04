#!/usr/bin/env python3
"""Verify bundled inputs. --write is for maintainers updating the bundle."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath

TOOLBOX = Path(__file__).resolve().parents[1]
ROOTS = ('vendor', 'prebuilt', 'models', 'protocols', 'config', 'scripts', 'simulator', 'packages', 'oss')
FILES = ('requirements.lock', 'manifests/components.json', 'manifests/python-packages.json')


def inventory(root):
    files = {}
    paths = [root / name for name in FILES]
    for name in ROOTS:
        paths.extend((root / name).rglob('*'))
    for path in sorted(paths):
        if '__pycache__' in path.parts:
            continue
        if path.is_symlink():
            raise ValueError(f'Bundled input must not be a symlink: {path}')
        if path.is_dir():
            continue
        stat = path.stat()
        files[path.relative_to(root).as_posix()] = {
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'size': stat.st_size, 'executable': bool(stat.st_mode & 0o111)}
    return files


def verify(root=TOOLBOX):
    manifest = json.loads((root / 'manifests/files.json').read_text())
    for name in manifest['files']:
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError(f'Invalid inventory path: {name}')
    actual = inventory(root)
    expected = manifest['files']
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(name for name in expected.keys() & actual.keys() if expected[name] != actual[name])
    if missing or extra or changed:
        raise ValueError(f'Bundle integrity failed: missing={missing[:8]}, extra={extra[:8]}, changed={changed[:8]}')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--write', action='store_true', help='Maintainer operation: record the reviewed input inventory')
    args = parser.parse_args()
    if args.write:
        data = {'format_version': 1, 'algorithm': 'sha256', 'files': inventory(TOOLBOX)}
        (TOOLBOX / 'manifests/files.json').write_text(json.dumps(data, indent=2) + '\n')
    manifest = verify()
    print(f'PASS: {len(manifest["files"])} bundled input files match their hashes, sizes and executable flags.')


if __name__ == '__main__':
    main()
