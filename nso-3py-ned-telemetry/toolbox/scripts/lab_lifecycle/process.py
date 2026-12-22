"""Detached component wrapper: durable identity, bounded stdout logs and exit state."""
import argparse
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time

from .support import COMPONENTS, identity, read, write


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, required=True)
    parser.add_argument('--owner', required=True)
    parser.add_argument('--component', choices=COMPONENTS, required=True)
    parser.add_argument('--launch', required=True)
    parser.add_argument('--cwd', required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    runtime = args.runtime_dir.resolve()
    path = runtime/'state/processes'/(args.component + '.json')
    record = read(path)
    if not record or record.get('launch') != args.launch or record.get('owner') != args.owner:
        raise RuntimeError('Component launch ownership changed')
    own = identity(os.getpid())
    if own['pgid'] != os.getpid():
        raise RuntimeError('Component wrapper requires its own session/process group')
    record.update(own, phase='starting', started_ns=time.time_ns())
    def save():
        current = read(path)
        if current and current.get('launch') == args.launch and current.get('owner') == args.owner:
            write(path, record)
    save()  # Identity is recoverable even if the launching CLI is killed.
    child = None
    requested = []
    def terminate(signum, _frame):
        if not requested:
            requested.append(time.monotonic())
            if child is not None and child.poll() is None:
                child.send_signal(signum)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, terminate)
    log = runtime/'logs'/(args.component + '.log')
    log.parent.mkdir(exist_ok=True)
    output = log.open('ab', buffering=0)
    try:
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if requested:
            raise InterruptedError('Launch was cancelled')
        child = subprocess.Popen(command, cwd=args.cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        child_info = identity(child.pid)
        record.update(phase='running', child_pid=child.pid, child_started=child_info['started'] if child_info else None)
        save()
        selector = selectors.DefaultSelector()
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            if requested and time.monotonic() - requested[0] > 20 and child.poll() is None:
                child.kill()
            ready = selector.select(timeout=0.2)
            if ready:
                data = os.read(child.stdout.fileno(), 65536)
                if not data:
                    break
                if output.tell() + len(data) > 5 * 1024 * 1024:
                    output.close()
                    (runtime/'logs'/(args.component + '.log.2')).unlink(missing_ok=True)
                    previous = runtime/'logs'/(args.component + '.log.1')
                    if previous.exists(): previous.replace(runtime/'logs'/(args.component + '.log.2'))
                    log.replace(previous)
                    output = log.open('ab', buffering=0)
                output.write(data)
            elif child.poll() is not None:
                break
        selector.close()
        child.stdout.close()
        record.update(phase='exited', exit_code=child.wait(timeout=5), finished_ns=time.time_ns())
    except BaseException as error:
        record.update(phase='failed', error=type(error).__name__ + ': ' + str(error), finished_ns=time.time_ns())
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        raise
    finally:
        output.close()
        save()


if __name__ == '__main__': main()
