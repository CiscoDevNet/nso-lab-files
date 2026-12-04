#!/usr/bin/env python3
"""Run the OSS in a prepared runtime's Python environment (foreground)."""
import argparse
import os
from pathlib import Path
import sys
from integrity import verify
from lab_env import DEFAULT_RUNTIME, TOOLBOX


def main():
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument('--runtime-dir', type=Path, default=DEFAULT_RUNTIME)
    args, remaining = parser.parse_known_args()
    runtime = args.runtime_dir.resolve()
    if Path(sys.prefix).resolve() != (runtime / 'venv').resolve():
        python = runtime / 'venv/bin/python'
        os.execv(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    verify()
    sys.path.insert(0, str(TOOLBOX / 'oss'))
    sys.argv = [sys.argv[0], *remaining]
    from lab_oss.server import main as serve
    serve()


if __name__ == '__main__':
    main()
