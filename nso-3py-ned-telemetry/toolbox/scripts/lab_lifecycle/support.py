"""Atomic state, per-runtime locking and process identity checks (Mac/Linux)."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid

COMPONENTS = ('simulator', 'kafka', 'nso', 'oss')


def coordinator(runtime, suffix):
    digest = hashlib.sha256(str(runtime).encode()).hexdigest()[:20]
    return runtime.parent / ('.nso-telemetry-' + digest + suffix)


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(value, output, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    os.replace(temporary, path)


@contextmanager
def locked(runtime):
    # Outside runtime so initial setup and factory reset use the same inode.
    path = coordinator(runtime,'.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another lifecycle command is running for this runtime') from None
        # A SIGKILL can bypass run()'s finally while a compiler/setup helper is
        # still alive. Its separate receipt survives outside the runtime, even
        # before initial setup has created the runtime ownership marker.
        helper_path = coordinator(runtime,'.helper.json')
        helper = read(helper_path)
        if helper:
            if helper.get('runtime') != str(runtime):
                raise ValueError('Helper receipt does not belong to this runtime')
            stop_group(helper,helper['owner'],'lifecycle-helper',10)
            helper_path.unlink(missing_ok=True)
        yield
    finally:
        os.close(descriptor)


def identity(pid):
    if type(pid) is not int or pid <= 1:
        return None
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'lstart=', '-o', 'pgid=', '-o', 'command='],
        text=True, capture_output=True, timeout=10)
    parts = result.stdout.strip().split(None, 6)
    if result.returncode or len(parts) != 7:
        return None
    return {'pid': pid, 'started': ' '.join(parts[:5]), 'pgid': int(parts[5]), 'command': parts[6]}


def tagged(pid, owner, component):
    # Captured internally, never logged or included in status: ps environment
    # can contain the user's NSO password. UUID markers prevent PID-reuse kills.
    result = subprocess.run(['ps', 'eww', '-p', str(pid), '-o', 'command='],
        text=True, capture_output=True, timeout=10)
    return (result.returncode == 0 and 'NSO_TELEMETRY_OWNER_UUID=' + owner in result.stdout
            and 'NSO_TELEMETRY_COMPONENT=' + component in result.stdout)


def members(group):
    result = subprocess.run(['ps', '-ax', '-o', 'pid=', '-o', 'pgid='],
        text=True, capture_output=True, timeout=10, check=True)
    return [int(parts[0]) for line in result.stdout.splitlines()
            if len(parts := line.split()) == 2 and int(parts[1]) == group]


def descendants(owner, component, executable_root=None):
    """Find marked sidecars that daemonized into separate process groups.

    Names only shortlist candidates. Authorization always requires the exact
    runtime UUID and component environment markers; environments never escape
    this function into logs, receipts or status.
    """
    if not owner: return []
    result = subprocess.run(['ps','-ax','-o','pid=','-o','pgid=','-o','comm='],
        text=True,capture_output=True,check=True,timeout=10)
    candidates=[]
    for line in result.stdout.splitlines():
        parts=line.split(None,2)
        if len(parts)!=3: continue
        name=Path(parts[2]).name.lower()
        if (name in ('java','agentwrapper','erl_child_setup','ncs.smp','beam.smp','sh','bash')
                or 'python' in name or (executable_root and parts[2].startswith(str(executable_root)+'/'))):
            candidates.append(parts[0])
    if not candidates:return []
    result = subprocess.run(['ps','eww','-p',','.join(candidates),'-o','pid=','-o','pgid=','-o','command='],
        text=True,capture_output=True,timeout=20)
    groups={}
    owner_pattern=r'(?:^|\s)NSO_TELEMETRY_OWNER_UUID='+re.escape(owner)+r'(?:\s|$)'
    component_pattern=r'(?:^|\s)NSO_TELEMETRY_COMPONENT=([a-z-]+)(?:\s|$)'
    for line in result.stdout.splitlines():
        parts=line.split(None,2)
        if len(parts)!=3 or not parts[0].isdigit() or not parts[1].isdigit():continue
        role=re.search(component_pattern,parts[2])
        if re.search(owner_pattern,parts[2]) and role and (role[1]==component if component else role[1] in COMPONENTS):
            group=int(parts[1])
            if group>1:groups.setdefault((group,role[1]),int(parts[0]))
    records=[]
    for (group,role),pid in groups.items():
        info=identity(pid)
        if info and info['pgid']==group:
            records.append(dict(info,owner=owner,component=role,child_pid=pid,child_started=info['started']))
    return records


def owned(record, owner, component):
    if (not record or record.get('owner') != owner or record.get('component') != component
            or type(record.get('pgid')) is not int or record['pgid'] <= 1):
        return False
    group = record['pgid']
    root = identity(record.get('pid'))
    if (root and root['pgid'] == group and root['started'] == record.get('started')
            and 'lab_process.py' in root['command'] and '--owner ' + owner in root['command']):
        return True
    child = identity(record.get('child_pid'))
    if (child and child['pgid'] == group and child['started'] == record.get('child_started')
            and tagged(child['pid'], owner, component)):
        return True
    # Recover a worker killed after spawning descendants. A surviving member
    # must still carry this runtime's unique marker; a bare PGID is insufficient.
    return any(tagged(pid, owner, component) for pid in members(group))


def supervised(record, owner, component):
    if not record or record.get('owner') != owner or record.get('component') != component:
        return False
    root = identity(record.get('pid'))
    return bool(root and root['started'] == record.get('started') and root['pgid'] == record.get('pgid')
                and 'lab_process.py' in root['command'] and '--owner ' + owner in root['command'])


def stop_group(record, owner, component, timeout=30):
    if not owned(record, owner, component):
        return False
    group = record['pgid']
    os.killpg(group, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not owned(record, owner, component):
            return True
        time.sleep(0.1)
    if owned(record, owner, component):
        os.killpg(group, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not owned(record, owner, component):
            return True
        time.sleep(0.1)
    raise TimeoutError('Owned process group did not stop: ' + component)


def remove(runtime, path):
    path = Path(path)
    if path.is_symlink() or not path.resolve().is_relative_to(runtime) or path.resolve() == runtime:
        raise ValueError('Refusing reset through a symlink or outside runtime: ' + str(path))
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def run(command, env, cwd, log, timeout=300):
    """Bounded build/helper invocation; cancel its entire owned child group."""
    log.parent.mkdir(parents=True, exist_ok=True)
    runtime = Path(env['NSO_TELEMETRY_RUNTIME_DIR']).resolve() if env.get('NSO_TELEMETRY_RUNTIME_DIR') else None
    receipt = coordinator(runtime,'.helper.json') if runtime else None
    owner = str(uuid.uuid4())
    child_env = dict(env,NSO_TELEMETRY_OWNER_UUID=owner,NSO_TELEMETRY_COMPONENT='lifecycle-helper')
    with log.open('a') as output:
        process = subprocess.Popen(command, env=child_env, cwd=cwd, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=True)
        try:
            if receipt:
                info = identity(process.pid) or {}
                write(receipt,{'runtime':str(runtime),'owner':owner,'component':'lifecycle-helper',
                    'pid':process.pid,'pgid':process.pid,'started':info.get('started'),
                    'child_pid':process.pid,'child_started':info.get('started')})
            code = process.wait(timeout=timeout)
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
            raise
        finally:
            if receipt and read(receipt,{}).get('owner') == owner:
                receipt.unlink(missing_ok=True)
    if code:
        raise RuntimeError('Command failed; inspect ' + str(log) + '\n' + log.read_text(errors='replace')[-2500:])
