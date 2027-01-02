#!/bin/bash
# Odysseus — one-command quick start for macOS (Apple Silicon).
#
#   ./start-macos.sh
#
# Installs everything Odysseus needs via Homebrew, sets up a local Python
# environment, and launches the app — so a generic Mac user can run it without
# knowing anything about venvs, pip, or uvicorn. Safe to re-run; it skips work
# that's already done.
#
# Why native (not Docker): Cookbook serves models on whatever machine Odysseus
# runs on, and Docker on macOS is a Linux VM with no access to the Metal GPU.
# Running natively lets Cookbook detect and use your Mac's GPU.
set -e

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

# Load .env so APP_PORT and APP_BIND are available without re-typing them on
# the command line every run — consistent with how app.py reads them via
# python-dotenv. Variables already set in the shell take priority over .env.
if [ -f .env ]; then
    while IFS='=' read -r key value; do
        [[ "$key" =~ ^[[:space:]]*# ]] && continue
        [[ -z "${key// }" ]] && continue
        value="${value%%#*}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        [ -n "$key" ] && [ -z "${!key+x}" ] && export "$key=$value"
    done < .env
fi

# Shell overrides (ODYSSEUS_PORT / ODYSSEUS_HOST) take top priority, then .env
# values (APP_PORT / APP_BIND), then built-in defaults.
PORT="${ODYSSEUS_PORT:-${APP_PORT:-7860}}"   # 7860, not 7000 — macOS AirPlay Receiver holds 7000.
HOST="${ODYSSEUS_HOST:-${APP_BIND:-127.0.0.1}}" # Set APP_BIND=0.0.0.0 in .env for LAN/Tailscale access.
# The port only reaches uvicorn as a flag, so export it too: everything that
# builds a URL for this instance — internal_api_base(), the companion pairing
# code, the MCP OAuth callback — reads APP_PORT and would otherwise assume 7000.
export APP_PORT="$PORT"
PROBE_HOST="$HOST"
if [ "$PROBE_HOST" = "0.0.0.0" ] || [ "$PROBE_HOST" = "::" ]; then
    PROBE_HOST="127.0.0.1"
fi

# Friendly message on any failure — re-running is safe (every step is idempotent).
trap 'echo; echo "✗ Setup failed above. It is safe to re-run ./start-macos.sh."; exit 1' ERR

echo "▶ Odysseus quick start for macOS"

# Fail fast if the port is already taken (e.g. a previous run still running).
if (exec 3<>"/dev/tcp/$PROBE_HOST/$PORT") 2>/dev/null; then
    echo "✗ Port $PORT is already in use on $PROBE_HOST. Stop what's using it, or pick another port:"
    echo "    ODYSSEUS_PORT=7900 ./start-macos.sh"
    exit 1
fi

# 1. Homebrew — the macOS package manager. We can't safely auto-install it
#    (it wants its own interactive confirmation), so point the user at it.
if ! command -v brew >/dev/null 2>&1; then
    echo
    echo "Homebrew is required but not installed. Install it (one command), then re-run this script:"
    echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
    echo
    echo "More info: https://brew.sh"
    exit 1
fi

# 2. Find a Python 3.11.5+ to build the environment with (minimum security
#    floor for soupsieve>=4.0.0; current maintained 3.11/3.12/3.13/3.14 patch
#    releases are recommended).
#    On Apple Silicon we require an *arm64* interpreter (Homebrew's, under
#    /opt/homebrew). A universal2 or x86 Python — e.g. the python.org installer
#    at /usr/local — produces a venv whose compiled extensions get loaded as the
#    wrong architecture when launched from the .app bundle (Cookbook then dies
#    with "incompatible architecture"). So on arm64 we only look under
#    /opt/homebrew and install Homebrew's python@3.11 if it's missing. On Intel
#    (or non-mac) we just use whatever Python 3.11.5+ is on PATH.
IS_INTEL_MAC=0
if [ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" != "arm64" ]; then
    IS_INTEL_MAC=1
fi

python_meets_min_version() {
    if [ "$IS_INTEL_MAC" -eq 1 ]; then
        "$1" -c 'import sys; raise SystemExit(0 if (3, 11, 5) <= sys.version_info < (3, 14) else 1)' 2>/dev/null
    else
        "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11, 5) else 1)' 2>/dev/null
    fi
}

PY=""
if [ "$(uname -m)" = "arm64" ]; then
    cands="/opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11"
elif [ "$IS_INTEL_MAC" -eq 1 ]; then
    # onnxruntime 1.23.2 (the last release with Intel Mac wheels) has no Python 3.14 build.
    cands="python3.13 python3.12 python3.11 python3"
else
    cands="python3 python3.14 python3.13 python3.12 python3.11"
fi
for cand in $cands; do
    p="$(command -v "$cand" 2>/dev/null)" || continue
    if python_meets_min_version "$p"; then
        PY="$p"; break
    fi
done

# System dependencies (each installed only if missing, so re-runs stay fast and
# don't re-hit Homebrew over the network):
#    - tmux      : Cookbook runs model downloads/serves in the background
#    - llama.cpp : a prebuilt, Metal-enabled llama-server so Cookbook can serve
#                  GGUF models on the GPU with no compile step
#    - python@3.11 : installed only if no suitable (arm64) Python was found above
#
# tmux and llama.cpp are needed only by Cookbook (local model serving), not to
# boot the core app. So if Homebrew can't install one right now we warn and keep
# going instead of aborting the whole launch. Python is required to build the
# venv, so that one stays fatal (handled by the PY check just below).

# Install a Homebrew formula only if its command isn't already present. A failed
# install warns but does not abort — Cookbook can be set up later.
brew_ensure() {
    if command -v "$1" >/dev/null 2>&1; then
        echo "  ✓ $2 already installed"
        return 0
    fi
    echo "  installing $2…"
    if ! brew install "$2"; then
        echo "  ⚠ Couldn't install $2 right now — Cookbook (local model serving) may be limited."
        echo "    You can install it later with:  brew install $2"
    fi
}

echo "▶ Checking dependencies (Homebrew)…"
if [ -n "$PY" ]; then
    echo "  (using $("$PY" --version 2>&1) at $PY)"
else
    echo "  installing python@3.11…"
    brew install python@3.11 || true
    PY="$(command -v /opt/homebrew/bin/python3.11 || command -v python3.11 || true)"
fi
brew_ensure tmux tmux
brew_ensure ffmpeg ffmpeg
brew_ensure llama-server llama.cpp
brew_ensure apfel apfel

if [ -z "$PY" ] || [ ! -x "$PY" ] || ! python_meets_min_version "$PY"; then
    if [ "$IS_INTEL_MAC" -eq 1 ]; then
        echo "✗ Couldn't find Python 3.11.5–3.13 to build the environment on Intel Mac (onnxruntime has no Python 3.14 wheel for Intel Macs)."
        echo "  Install a supported Python: brew install python@3.13  (or python@3.12 / python@3.11)"
    else
        echo "✗ Couldn't find Python 3.11.5+ to build the environment with (current maintained patch release recommended)."
        echo "  Check: ls /opt/homebrew/bin/python3*  (or install/upgrade: brew install python@3.11)"
    fi
    exit 1
fi

# 3. Python environment + dependencies (kept inside the repo, in venv/).
#    Named `venv` to match the manual steps and build-macos-app.sh, so the
#    clickable .app reuses this same environment.
VENV_PY="./venv/bin/python3"
if [ -x "$VENV_PY" ] && ! python_meets_min_version "$VENV_PY"; then
    OLD_VER="$("$VENV_PY" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo unknown)"
    if [ "$IS_INTEL_MAC" -eq 1 ]; then
        echo "✗ Existing venv uses Python $OLD_VER, which is outside the supported 3.11.5–3.13 range for Intel Macs."
    else
        echo "✗ Existing venv uses Python $OLD_VER, which is below the minimum supported 3.11.5 (required for patched soupsieve>=4.0.0)."
    fi
    echo "  Upgrade Python to a current maintained patch release, remove ./venv, and re-run ./start-macos.sh:"
    echo "    rm -rf venv && ./start-macos.sh"
    exit 1
fi
# --- BEGIN_APP_VENV_HELPERS ---
compute_req_hash() {
    "$1" -c 'import hashlib, pathlib; print(hashlib.sha256(b"".join(pathlib.Path(p).read_bytes() for p in ("requirements.txt", "requirements-bootstrap.txt"))).hexdigest())'
}

install_app_requirements() {
    local py_bin="$1"
    if ! "$py_bin" -m pip install --quiet --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt; then
        return 1
    fi
    if ! "$py_bin" -m pip install -r requirements.txt; then
        return 1
    fi
    local req_hash
    req_hash="$(compute_req_hash "$py_bin")" || return 1
    printf '%s\n' "$req_hash" > "venv/.requirements_hash"
}

recreate_contaminated_venv() {
    local base_py="$1"
    local venv_py="$2"
    local backup_dir=""
    local attempt=0
    while [ "$attempt" -lt 10 ]; do
        backup_dir="venv.backup.$$.$(date +%s).${RANDOM}"
        if [ ! -e "$backup_dir" ] && [ ! -L "$backup_dir" ]; then
            break
        fi
        backup_dir=""
        attempt=$((attempt + 1))
    done
    if [ -z "$backup_dir" ]; then
        echo "✗ Could not allocate a unique backup path for ./venv; refusing to launch contaminated environment." >&2
        return 1
    fi
    echo "▶ Existing app-managed venv contains forbidden chromadb/orjson packages."
    echo "  Rebuilding ./venv cleanly at its final path while preserving .env, data/, and logs/..."
    if ! mv venv "$backup_dir"; then
        echo "✗ Could not move existing ./venv to $backup_dir; refusing to launch contaminated environment." >&2
        return 1
    fi

    local rebuild_ok=0
    if "$base_py" -m venv venv && install_app_requirements "$venv_py"; then
        local post_out=""
        local post_rc=0
        post_out="$("$venv_py" scripts/check_no_orjson.py --installed 2>&1)" || post_rc=$?
        if [ "$post_rc" -eq 0 ]; then
            rebuild_ok=1
        else
            echo "✗ Rebuilt ./venv failed dependency guard (exit $post_rc):" >&2
            printf '%s\n' "$post_out" >&2
        fi
    fi

    if [ "$rebuild_ok" -eq 1 ]; then
        rm -rf "$backup_dir"
        return 0
    fi

    echo "✗ Failed to rebuild clean ./venv; restoring previous ./venv from $backup_dir." >&2
    rm -rf venv
    if mv "$backup_dir" venv; then
        echo "  Previous ./venv was restored, and .env, data/, and logs/ were untouched." >&2
    else
        echo "✗ Failed to restore $backup_dir back to ./venv; backup remains at ./$backup_dir and was not deleted." >&2
        echo "  .env, data/, and logs/ were untouched; inspect ./$backup_dir manually before re-running ./start-macos.sh." >&2
    fi
    echo "  Odysseus will not launch with a contaminated environment; fix network/install issues and re-run ./start-macos.sh." >&2
    return 1
}

ensure_app_venv() {
    local base_py="$1"
    local venv_py="$2"
    local rebuilt=0

    if [ -x "$venv_py" ] && "$venv_py" -m pip --version >/dev/null 2>&1; then
        local guard_out=""
        local guard_rc=0
        guard_out="$("$venv_py" scripts/check_no_orjson.py --installed 2>&1)" || guard_rc=$?
        if [ "$guard_rc" -eq 0 ]; then
            :
        elif [ "$guard_rc" -eq 3 ]; then
            recreate_contaminated_venv "$base_py" "$venv_py" || return 1
            rebuilt=1
        else
            echo "✗ Dependency guard failed unexpectedly (exit $guard_rc); leaving ./venv untouched." >&2
            if [ -n "$guard_out" ]; then
                printf '%s\n' "$guard_out" >&2
            fi
            echo "  Inspect scripts/check_no_orjson.py and ./venv before re-running ./start-macos.sh." >&2
            return 1
        fi
    fi

    if [ "$rebuilt" -eq 0 ]; then
        if [ ! -x "$venv_py" ] || ! "$venv_py" -m pip --version >/dev/null 2>&1; then
            [ -d venv ] && { echo "▶ Existing venv is incomplete (no working pip) - rebuilding..."; rm -rf venv; }
            echo "▶ Creating Python environment..."
            "$base_py" -m venv venv || return 1
        fi
        local req_hash
        req_hash="$(compute_req_hash "$venv_py")" || return 1
        local req_hash_file="venv/.requirements_hash"
        if [ ! -f "$req_hash_file" ] || [ "$req_hash" != "$(cat "$req_hash_file" 2>/dev/null)" ]; then
            echo "▶ Installing Python packages (first run downloads a few - can take a few minutes)..."
            install_app_requirements "$venv_py" || return 1
        else
            echo "▶ Python packages up to date - skipping install"
        fi
        local final_out=""
        local final_rc=0
        final_out="$("$venv_py" scripts/check_no_orjson.py --installed 2>&1)" || final_rc=$?
        if [ "$final_rc" -ne 0 ]; then
            echo "✗ Dependency guard rejected ./venv after install (exit $final_rc):" >&2
            printf '%s\n' "$final_out" >&2
            return 1
        fi
    fi
    return 0
}
# --- END_APP_VENV_HELPERS ---

ensure_app_venv "$PY" "$VENV_PY"

# 4. First-run setup: creates data dirs (idempotent — does nothing if already
#    set up). On loopback the browser creates the first account. Suppress its
#    manual run hint — we launch the server ourselves just below.
echo "▶ Preparing Odysseus…"
APP_BIND="$HOST" ODYSSEUS_SKIP_RUN_HINT=1 ./venv/bin/python setup.py

# Opening web pages needs its own small program and a Chrome (about 200 MB, first run only).
echo "▶ Checking the web browser tool…"
if BROWSER_BIN="$("$VENV_PY" scripts/install_agent_browser.py venv/agent-browser)"; then
    export AGENT_BROWSER_BIN="$PWD/$BROWSER_BIN"
else
    echo "  Odysseus works without it, but cannot open web pages. Run ./start-macos.sh again to retry."
fi

# Local provider bootstrap.
#     On Apple Silicon macOS, Apfel is treated as a sibling local model server
#     to Ollama: if Homebrew has it installed, we start its OpenAI-compatible
#     server on the port next to Ollama, since the default port is 11434 and that's busy (because of ollama).
MACHINE_ARCH="$(uname -m)"
APFEL_PID=""
if [ "$MACHINE_ARCH" = "arm64" ]; then
    if command -v apfel >/dev/null 2>&1; then
        APFEL_LOG="${TMPDIR:-/tmp}/odysseus-apfel.log"
        echo "▶ Starting Apfel server in the background on port 11435…"
        echo "  logging to $APFEL_LOG"
        nohup apfel --serve --port 11435 >"$APFEL_LOG" 2>&1 &
        APFEL_PID=$!
    else
        echo "▶ Apfel is not installed (brew formula missing); skipping Apfel server bootstrap."
    fi
else
    echo "▶ Non-ARM macOS detected; skipping Apfel server bootstrap."
fi

# ChromaDB backs the tool index and vector RAG. Use the standalone Rust CLI
# binary (pinned cli-1.4.4, matching commit 11f3c7435e / server 1.5.9) so
# local vector storage runs without Python chromadb or vulnerable orjson.
# Skip local bootstrap when one is already reachable or CHROMADB_HOST is remote.
CHROMA_PID=""
CHROMA_HOST="${CHROMADB_HOST:-localhost}"   # what the app connects to
CHROMA_PORT="${CHROMADB_PORT:-8100}"
CHROMA_CLI_TAG="cli-1.4.4"
# Bind + probe on IPv4 loopback: the app's "localhost" resolves to 127.0.0.1,
# but binding chroma to the literal "localhost" can land on IPv6 ::1, which the
# app can't then reach. Pin both to 127.0.0.1.
case "$CHROMA_HOST" in
    localhost|127.0.0.1) CHROMA_BIND="127.0.0.1" ;;
    0.0.0.0)             CHROMA_BIND="0.0.0.0" ;;
    *)                   CHROMA_BIND="" ;;   # remote host - don't start locally
esac

ensure_standalone_chroma_bin() {
    CHROMA_BIN=""
    if [ -n "${ODYSSEUS_CHROMA_BIN:-}" ] && [ -x "$ODYSSEUS_CHROMA_BIN" ]; then
        CHROMA_BIN="$ODYSSEUS_CHROMA_BIN"
        return 0
    fi
    local target_dir="$PWD/data/bin"
    local target_bin="$target_dir/chroma"
    local asset=""
    local expected_sha=""
    case "$MACHINE_ARCH" in
        arm64)
            asset="chroma-macos-arm64"
            expected_sha="3daa51a58f3792092e53b1a2ab574478665d07868fbd6cd6730a60a1794663e5"
            ;;
        x86_64)
            asset="chroma-macos-intel"
            expected_sha="cdd321ef684e6b86226faae4023c7b07a68ec1363460cecf9ac3ce5a843cff57"
            ;;
        *)
            echo "  ⚠ Unsupported macOS architecture ($MACHINE_ARCH) for standalone Chroma CLI."
            return 1
            ;;
    esac

    if [ -x "$target_bin" ] && printf '%s  %s\n' "$expected_sha" "$target_bin" | shasum -a 256 -c - >/dev/null 2>&1; then
        CHROMA_BIN="$target_bin"
        return 0
    fi

    if ! mkdir -p "$target_dir"; then
        echo "  ⚠ Could not create directory $target_dir for standalone ChromaDB binary." >&2
        return 1
    fi
    local tmp_bin=""
    _CHROMA_TMP_BIN=""
    local prev_int_trap prev_term_trap prev_exit_trap
    prev_int_trap="$(trap -p INT)"
    prev_term_trap="$(trap -p TERM)"
    prev_exit_trap="$(trap -p EXIT)"
    _cleanup_chroma_tmp() {
        if [ -n "${_CHROMA_TMP_BIN:-}" ] && [ -e "$_CHROMA_TMP_BIN" ]; then
            rm -f "$_CHROMA_TMP_BIN"
        fi
        _CHROMA_TMP_BIN=""
    }
    _restore_chroma_traps() {
        trap - RETURN
        if [ -n "$prev_int_trap" ]; then eval "$prev_int_trap"; else trap - INT; fi
        if [ -n "$prev_term_trap" ]; then eval "$prev_term_trap"; else trap - TERM; fi
        if [ -n "$prev_exit_trap" ]; then eval "$prev_exit_trap"; else trap - EXIT; fi
    }
    trap '_cleanup_chroma_tmp; _restore_chroma_traps' RETURN
    trap '_cleanup_chroma_tmp; exit 130' INT
    trap '_cleanup_chroma_tmp; exit 143' TERM
    trap '_cleanup_chroma_tmp' EXIT

    if ! tmp_bin="$(mktemp "${target_dir}/chroma.tmp.XXXXXX")"; then
        echo "  ⚠ Could not create temporary file in $target_dir for standalone ChromaDB binary." >&2
        return 1
    fi
    _CHROMA_TMP_BIN="$tmp_bin"
    local url="https://github.com/chroma-core/chroma/releases/download/${CHROMA_CLI_TAG}/${asset}"
    echo "▶ Downloading standalone ChromaDB server (${CHROMA_CLI_TAG}, ${asset})..."
    if ! curl -fsSL --proto '=https' --tlsv1.2 --retry 3 "$url" -o "$tmp_bin"; then
        _cleanup_chroma_tmp
        echo "  ⚠ Could not download standalone ChromaDB binary (offline or GitHub unavailable)."
        return 1
    fi
    if ! printf '%s  %s\n' "$expected_sha" "$tmp_bin" | shasum -a 256 -c - >/dev/null 2>&1; then
        _cleanup_chroma_tmp
        echo "  ⚠ Checksum verification failed for ${asset}; refusing to run unverified binary."
        return 1
    fi
    if ! chmod 0755 "$tmp_bin"; then
        _cleanup_chroma_tmp
        echo "  ⚠ Failed to set executable permissions on ${tmp_bin}; refusing to run unverified binary." >&2
        return 1
    fi
    if ! mv "$tmp_bin" "$target_bin"; then
        _cleanup_chroma_tmp
        echo "  ⚠ Failed to install verified standalone ChromaDB binary at ${target_bin}; refusing to run unverified binary." >&2
        return 1
    fi
    _CHROMA_TMP_BIN=""
    CHROMA_BIN="$target_bin"
    return 0
}

CHROMA_BIN=""
if (exec 3<>"/dev/tcp/127.0.0.1/$CHROMA_PORT") 2>/dev/null; then
    echo "▶ ChromaDB already running on 127.0.0.1:$CHROMA_PORT - using it."
elif [ -z "$CHROMA_BIND" ]; then
    echo "▶ CHROMADB_HOST=$CHROMA_HOST is remote - not starting a local ChromaDB."
elif ensure_standalone_chroma_bin && [ -x "$CHROMA_BIN" ]; then
    CHROMA_LOG="${TMPDIR:-/tmp}/odysseus-chromadb.log"
    echo "▶ Starting standalone ChromaDB in the background on $CHROMA_BIND:$CHROMA_PORT..."
    echo "  logging to $CHROMA_LOG"
    nohup "$CHROMA_BIN" run --host "$CHROMA_BIND" --port "$CHROMA_PORT" --path "$PWD/data/chroma" >"$CHROMA_LOG" 2>&1 &
    CHROMA_PID=$!
    # Odysseus connects to it once, at startup.
    for _ in $(seq 30); do
        (exec 3<>"/dev/tcp/127.0.0.1/$CHROMA_PORT") 2>/dev/null && break
        kill -0 "$CHROMA_PID" 2>/dev/null || break
        sleep 1
    done
else
    echo "▶ Standalone ChromaDB binary unavailable; skipping (tool index and RAG will run in keyword-only mode)."
fi

# Private web search. The first run downloads it (about a minute, in the background);
# until it is up, web search uses DuckDuckGo.
SEARXNG_LOG="${TMPDIR:-/tmp}/odysseus-searxng.log"
nohup "$VENV_PY" scripts/local_searxng.py venv/searxng >"$SEARXNG_LOG" 2>&1 &
SEARXNG_PID=$!

# 5. Launch. Bind to loopback by default; opt into LAN/Tailscale with
#    ODYSSEUS_HOST=0.0.0.0.
URL_HOST="$HOST"
if [ "$URL_HOST" = "0.0.0.0" ] || [ "$URL_HOST" = "::" ]; then
    URL_HOST="127.0.0.1"
fi
URL="http://$URL_HOST:$PORT"
TAILSCALE_URL=""
if [ "$HOST" = "0.0.0.0" ] && command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
    if [ -n "$TS_IP" ]; then
        TAILSCALE_URL="http://$TS_IP:$PORT"
    fi
fi

# Open the browser automatically once the server is accepting connections — so
# the URL isn't lost in the startup logs that keep scrolling. Runs in the
# background and is cleaned up when the server stops. Skip with
# ODYSSEUS_NO_OPEN=1 (e.g. over SSH / headless).
POLLER_PID=""
if [ -z "$ODYSSEUS_NO_OPEN" ] && command -v open >/dev/null 2>&1; then
    (
        for _ in $(seq 1 90); do
            if (exec 3<>"/dev/tcp/$PROBE_HOST/$PORT") 2>/dev/null; then
                printf '\n'
                printf '  ┌────────────────────────────────────────────┐\n'
                printf '  │  ✓ Odysseus is ready — opening your browser  │\n'
                printf '  │     %-40s │\n' "$URL"
                printf '  │     (Press Ctrl+C in this window to stop)    │\n'
                printf '  └────────────────────────────────────────────┘\n\n'
                open "$URL"
                break
            fi
            sleep 1
        done
    ) &
    POLLER_PID=$!
fi

# Setup is done — drop the setup-failure handler, and clean up the background
# opener when the server exits or the user presses Ctrl+C.
trap - ERR
trap 'set +e; [ -n "$POLLER_PID" ] && kill "$POLLER_PID" 2>/dev/null; [ -n "$APFEL_PID" ] && kill "$APFEL_PID" 2>/dev/null; [ -n "$CHROMA_PID" ] && kill "$CHROMA_PID" 2>/dev/null; kill "$SEARXNG_PID" 2>/dev/null' EXIT INT TERM

echo
echo "▶ Starting Odysseus — it will open in your browser at $URL"
if [ -n "$TAILSCALE_URL" ]; then
    echo "  Tailscale/LAN URL: $TAILSCALE_URL"
fi
echo "  (this takes a few seconds; press Ctrl+C here to stop)"
echo
"$VENV_PY" -m uvicorn app:app --host "$HOST" --port "$PORT"
