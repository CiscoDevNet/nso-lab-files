#!/usr/bin/env bash
# Run in a child shell so errors cannot close the learner's terminal.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    printf 'Run this script with: bash toolbox/scripts/shutdown.sh\n' >&2
    return 2
fi
set -euo pipefail

lab_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
lab_runtime="${LAB_RUNTIME:-$lab_root/.runtime}"
cd -- "$lab_root"

printf 'Stopping the lab...\n'
state="$(python3 toolbox/scripts/lab.py stop --runtime-dir "$lab_runtime")"
printf '%s\n' "$state" | python3 -c '
import json, sys

state = json.load(sys.stdin)
components = state.get("components", {})
required = {"simulator", "kafka", "nso", "oss"}
if (state.get("stage") != "STOPPED" or not required.issubset(components)
        or any(c.get("owned_running") is not False or c.get("owned_groups") != [] for c in components.values())):
    print(json.dumps(state, indent=2), file=sys.stderr)
    sys.exit("Lab shutdown is incomplete. Check the reported component state and logs.")
if state.get("cleanup_warnings") or state.get("error"):
    print(json.dumps(state, indent=2), file=sys.stderr)
    sys.exit("Lab processes stopped, but cleanup reported errors. Check the details above.")
print("All lab components stopped successfully.")
print("You can close the OSS WebUI.")
'
