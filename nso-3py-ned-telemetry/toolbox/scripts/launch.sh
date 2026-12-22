#!/usr/bin/env bash
# Source this file so later learner commands keep the selected environment.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    printf 'Run this launcher with: source toolbox/scripts/launch.sh\n' >&2
    exit 2
fi

_nso_lab_step() {
    local label="$1" result
    shift
    printf '\n%s...\n' "$label" >&2
    if "$@"; then
        return 0
    else
        result=$?
        printf '%s failed (exit %s). Correct the reported problem before retrying.\n' \
            "$label" "$result" >&2
        return "$result"
    fi
}

nso_lab_launch() {
    local lab_root start_output status_json web_url result
    if [[ ! -r "${NCS_DIR:-}/ncsrc" ]]; then
        printf 'NCS_DIR must point to the supplied NSO installation containing ncsrc.\n' >&2
        return 1
    fi
    lab_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)" || return $?
    export LAB_ROOT="$lab_root"
    export LAB_RUNTIME="${LAB_RUNTIME:-$LAB_ROOT/.runtime}"
    cd -- "$LAB_ROOT" || return $?

    _nso_lab_step 'Loading the NSO environment' source "$NCS_DIR/ncsrc" || return $?
    _nso_lab_step 'Checking NSO' ncs --version || return $?
    _nso_lab_step 'Checking Java' java --version || return $?
    _nso_lab_step 'Checking Python' python3 --version || return $?
    _nso_lab_step 'Verifying the toolbox' python3 toolbox/scripts/integrity.py || return $?
    _nso_lab_step 'Preparing the toolbox' python3 toolbox/scripts/lab.py setup \
        --runtime-dir "$LAB_RUNTIME" --oss-host "${LAB_OSS_HOST:-0.0.0.0}" \
        --oss-port "${LAB_OSS_PORT:-8080}" \
        --nso-http-port "${LAB_NSO_HTTP_PORT:-8081}" || return $?
    _nso_lab_step 'Loading the lab environment' source "$LAB_RUNTIME/environment.sh" || return $?

    # Capture startup output until readiness has been checked. A successful
    # process exit alone does not guarantee that the lab reached READY.
    printf '\nStarting the lab...\n' >&2
    if start_output="$(python3 toolbox/scripts/lab.py start --runtime-dir "$LAB_RUNTIME" 2>&1)"; then
        :
    else
        result=$?
        printf '%s\n' "$start_output" >&2
        printf 'Starting the lab failed (exit %s). Correct the reported problem before retrying.\n' "$result" >&2
        return "$result"
    fi
    if status_json="$(_nso_lab_step 'Checking lab status' \
        python3 toolbox/scripts/lab.py status --runtime-dir "$LAB_RUNTIME")"; then
        :
    else
        result=$?
        return "$result"
    fi
    if web_url="$(_nso_lab_step 'Confirming telemetry readiness' python3 -c '
import json, os, sys
state = json.load(sys.stdin)
if not (state.get("stage") == "READY" and state.get("readiness", {}).get("ready")
        and state.get("northbound", {}).get("connected")):
    sys.exit("Lab is not READY: " + str(state.get("error") or state.get("readiness", {}).get("reason") or state.get("stage")))
print(os.environ.get("DEVENV_APP_URL", "").strip() or state["url"])
' <<< "$status_json")"; then
        printf '%s\n\nAll started successfully.\n' "$status_json"
        printf 'Now click on this link to access the WebUI: %s\n' "$web_url"
    else
        result=$?
        printf '%s\n' "$status_json" >&2
        return "$result"
    fi
}

nso_lab_launch
