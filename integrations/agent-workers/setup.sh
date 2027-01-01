#!/bin/sh
# Install the Python bridge in this directory. No system package or service changes.
set -eu
cd "$(dirname "$0")"
python_bin=${PYTHON:-python3}
if ! command -v "$python_bin" >/dev/null || ! "$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo 'Install Python 3.11+ or select an interpreter with PYTHON=python3.12 sh setup.sh.' >&2
    exit 1
fi
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    echo 'Install Docker Engine and the Docker Compose v2 plugin for this Linux host.' >&2
    exit 1
fi
if [ -n "${DOCKER_CONTEXT:-}" ] || [ -z "${DOCKER_HOST:-}" ]; then
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
else
    endpoint=$DOCKER_HOST
fi
case "$endpoint" in
    unix:///*) ;;
    *) echo 'Use a local Docker Unix socket. Standalone workers bind files from this host.' >&2; exit 1 ;;
esac
if ! engine=$(docker info --format '{{.OSType}}'); then
    echo 'Start Docker and use an account authorized to access it.' >&2
    exit 1
fi
if [ "$engine" != linux ]; then
    echo 'Workers require a Linux container engine.' >&2
    exit 1
fi
if ! "$python_bin" -m venv .venv || ! .venv/bin/python -m pip --version >/dev/null; then
    echo 'Install venv and pip support for the selected Python interpreter and retry.' >&2
    exit 1
fi
.venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
.venv/bin/python install_panel.py
chmod +x worker
./worker test
./worker check
./worker check wordpress
./worker check modern-web
./worker check internal-tools
echo 'Ready. Run ./worker smoke to test a disposable guestbook, or ./worker start to keep it open.'
