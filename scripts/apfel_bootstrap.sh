#!/bin/bash
# Apfel bootstrap helpers for start-macos.sh. Sourced, not executed.
#
# A TCP listener on Apfel's port is not enough to prove Apfel owns it: a user
# may have moved Ollama (or another OpenAI-compatible server) to 11435. Check
# the process name first, then fingerprint the OpenAI-compatible /v1/models
# response for Apple's model metadata before adopting the listener.

# Print one of:
#   free                 - nothing is listening on the port
#   apfel <pid>          - the listener is Apfel (by process name or endpoint)
#   other <pid> <owner>  - something else owns the port
#   unknown <pid>        - the port is busy but ownership could not be checked
apfel_port_state() {
    local port="${1:-11435}" pid owner
    if ! command -v lsof >/dev/null 2>&1; then
        echo "unknown"
        return 0
    fi

    pid="$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | head -n 1)"
    if [ -z "$pid" ]; then
        echo "free"
        return 0
    fi

    owner="$(ps -p "$pid" -o comm= 2>/dev/null || true)"
    owner="${owner##*/}"
    if [ "$owner" = "apfel" ]; then
        echo "apfel $pid"
        return 0
    fi

    if apfel_endpoint_matches "$port"; then
        echo "apfel $pid"
        return 0
    fi

    echo "other $pid ${owner:-unknown}"
}

# True when /v1/models carries Apple's model metadata. Apfel returns
# "owned_by": "apple"; Ollama and other local servers do not.
apfel_endpoint_matches() {
    local port="${1:-11435}"
    command -v curl >/dev/null 2>&1 || return 1
    curl -fsS --max-time 2 "http://127.0.0.1:$port/v1/models" 2>/dev/null \
        | grep -Eq '"owned_by"[[:space:]]*:[[:space:]]*"apple"'
}

# Start or adopt Apfel on <port>. Sets APFEL_PID only when this run started the
# server, so the launcher's EXIT trap never kills a server it did not own.
bootstrap_apfel() {
    local port="${1:-11435}" state owner
    APFEL_PID=""
    state="$(apfel_port_state "$port")"

    case "$state" in
        "free")
            if command -v apfel >/dev/null 2>&1; then
                APFEL_LOG="${TMPDIR:-/tmp}/odysseus-apfel.log"
                echo "▶ Starting Apfel server in the background on port ${port}…"
                echo "  logging to $APFEL_LOG"
                nohup apfel --serve --port "$port" >"$APFEL_LOG" 2>&1 &
                APFEL_PID=$!
            else
                echo "▶ Apfel is not installed (brew formula missing); skipping Apfel server bootstrap."
            fi
            ;;
        apfel\ *)
            echo "▶ Apfel already running on 127.0.0.1:$port — using it."
            ;;
        other\ *)
            owner="${state#other }"
            owner="${owner#* }"
            echo "✗ Port $port is in use by ${owner:-another service}, not Apfel."
            echo "  Not starting Apfel and not stopping that process."
            echo "  Move it off port $port to enable local Apple Intelligence."
            ;;
        *)
            echo "✗ Could not identify the service on 127.0.0.1:$port."
            echo "  Not starting Apfel on a port that is already in use."
            ;;
    esac
}
