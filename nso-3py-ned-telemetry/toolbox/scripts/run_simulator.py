#!/usr/bin/env python3
"""Run four independent gNMI devices; stop with SIGINT/SIGTERM."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading

from lab_env import DEFAULT_RUNTIME, TOOLBOX


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--base-port', type=int, help='Override the four consecutive gNMI ports')
    parser.add_argument('--control-port', type=int)
    parser.add_argument('--state-dir', type=Path, help='Override persistent device state directory for isolated tests')
    args = parser.parse_args()
    runtime = args.runtime_dir.resolve()
    python = runtime / 'venv/bin/python'
    if Path(sys.prefix).resolve() != (runtime / 'venv').resolve():
        os.execv(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    sys.path[:0] = [str(runtime / 'python'), str(TOOLBOX / 'simulator')]
    from telemetry_sim.schema import Schema
    from telemetry_sim.server import Simulator
    config = json.loads((TOOLBOX / 'config/lab.json').read_text())['ports']
    ports = {f'xr-{i}': args.base_port + i - 1 if args.base_port else config[f'xr_{i}'] for i in range(1, 5)}
    (runtime / 'logs').mkdir(exist_ok=True)
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopped.set())
    simulator = Simulator(Schema(), ports, args.control_port or config['simulator_control'],
                          state_dir=args.state_dir or runtime / 'state/simulator', trace_file=runtime / 'logs/simulator-wire.jsonl')
    try:
        simulator.start()
        print(json.dumps({'status': 'ready', 'devices': ports,
                          'control_port': args.control_port or config['simulator_control']}), flush=True)
        stopped.wait()
    finally:
        simulator.close()


if __name__ == '__main__':
    main()
