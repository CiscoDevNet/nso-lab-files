"""Shared setup paths and environment. No runtime data is stored in vendor/."""
import os
from pathlib import Path
import shutil

TOOLBOX = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME = TOOLBOX.parent / '.runtime'


def environment(runtime, ncs_dir):
    runtime, ncs_dir = Path(runtime).resolve(), Path(ncs_dir).resolve()
    env = dict(os.environ)
    env['NCS_DIR'] = str(ncs_dir)
    env['ANT_HOME'] = str(TOOLBOX / 'vendor/ant')
    env['PATH'] = os.pathsep.join([str(runtime / 'venv/bin'), str(TOOLBOX / 'vendor/ant/bin'),
                                 str(ncs_dir / 'bin'), env.get('PATH', '')])
    env['PYTHONPATH'] = os.pathsep.join([str(runtime / 'python'), str(ncs_dir / 'src/ncs/pyapi')])
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['LOG_DIR'] = str(runtime / 'logs/kafka')
    env['KAFKA_HEAP_OPTS'] = '-Xms256m -Xmx512m'
    env['NED_TELEMETRY_PLUGIN_API_DIR'] = str(runtime / 'packages/ned-telemetry-plugin-api')
    env['NSO_TELEMETRY_RUNTIME_DIR'] = str(runtime)
    return env


def ncs_directory(value):
    value = value or os.environ.get('NCS_DIR')
    if not value:
        raise ValueError('Set NCS_DIR and source its ncsrc, or pass --ncs-dir.')
    path = Path(value).resolve()
    if not (path / 'bin/ncs').is_file():
        raise ValueError(f'NSO installation not found: {path}')
    return path


def make_command():
    for name in ('gmake', 'make'):
        path = shutil.which(name)
        if path:
            return path
    raise ValueError('GNU Make is required in the supplied environment.')
