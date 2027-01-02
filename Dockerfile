# Both stages need the fixed native decoder, including curl in the builder and
# distro Node in the runtime. A cached Python base may predate the Debian fix.
FROM python:3.14.10-slim AS brotli-base
COPY scripts/check_brotli.py /usr/local/bin/check-brotli.py
COPY scripts/check_ca_trust.py /usr/local/bin/check-ca-trust.py
# Check inherited trust before the first HTTPS package request, retaining Debian's
# signed archive verification. Refresh explicit base security packages cleanly
# without using apt-get upgrade (keeps hadolint DL3005 clean).
RUN python /usr/local/bin/check-ca-trust.py --system \
    && sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends libbrotli1 \
        apt \
        libapt-pkg7.0 \
        libzstd1 \
        login.defs \
        passwd \
    && python /usr/local/bin/check-brotli.py \
    && rm -rf /var/lib/apt/lists/*

# ---- builder: patch + build wheels for Real-ESRGAN's broken-on-3.14 deps ----
# basicsr/gfpgan/facexlib read their version via exec()+locals()['__version__'],
# which raises KeyError on Python 3.13+ (PEP 667). Build patched wheels here so
# the final image / Cookbook never has to compile the broken sdists. See
# docker/build-realesrgan-wheels.sh for the full rationale.
FROM brotli-base AS realesrgan-wheels
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/check_ca_trust.py /usr/local/bin/check-ca-trust.py
RUN python /usr/local/bin/check-ca-trust.py --system
COPY requirements-bootstrap.txt /tmp/requirements-bootstrap.txt
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements-bootstrap.txt \
    && python /usr/local/bin/check-ca-trust.py --python
COPY docker/build-realesrgan-wheels.sh /usr/local/bin/build-realesrgan-wheels.sh
RUN bash /usr/local/bin/build-realesrgan-wheels.sh /wheels

FROM brotli-base

# System deps. tmux is required by Cookbook for background downloads/serves.
# openssh-client is required for Cookbook remote server tests, setup, probes,
# downloads, and serves from Docker installs.
# git/cmake are required when Cookbook builds llama.cpp on first llama.cpp
# launch inside Docker.
# nodejs/npm provide npx for the built-in Browser MCP server.
# chromium provides the actual browser binary used by that MCP server.
# fontconfig + Noto CJK provide real fallback glyphs for multilingual pages;
# Chromium otherwise renders Chinese/Japanese/Korean labels as empty boxes.
# iproute2/iputils-ping/net-tools/dnsutils/nmap give Docker-hosted agents the
# basic network inspection toolkit expected by local LAN/debugging tasks.
# gosu lets the entrypoint drop privileges cleanly so signals still reach
# uvicorn directly (no extra shell layer like `su`/`sudo` would add).
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    curl \
    ca-certificates \
    git \
    nodejs \
    npm \
    chromium \
    ffmpeg \
    fontconfig \
    fonts-noto-cjk \
    tmux \
    openssh-client \
    iproute2 \
    iputils-ping \
    net-tools \
    dnsutils \
    nmap \
    gosu \
    libgl1 \
    libglib2.0-0t64 \
    libxcb1 \
    libmagic1 \
    && python /usr/local/bin/check-brotli.py --node /usr/bin/node \
    && rm -rf /var/lib/apt/lists/*

# Refresh both Python trust bundles before installing application dependencies.
# System roots also serve web fetches, webhooks, curl, and Node's OpenSSL mode.
COPY scripts/check_ca_trust.py /usr/local/bin/check-ca-trust.py
RUN python /usr/local/bin/check-ca-trust.py --system
COPY requirements-bootstrap.txt /tmp/requirements-bootstrap.txt
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements-bootstrap.txt \
    && python /usr/local/bin/check-ca-trust.py --python
ENV NODE_OPTIONS=--use-openssl-ca \
    GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/etc/ssl/certs/ca-certificates.crt

# Chromium has a separate root store. Distrust the compromised intermediate
# public keys explicitly, including cross-signs, without waiting for CRL updates.
COPY docker/chromium-emudhra.json /etc/chromium/policies/managed/odysseus-emudhra.json

# Private browser automation wrapper used by the native `private_browser` tool.
# Chromium is installed above, so agent-browser can drive the existing browser
# binary without paying `npx` startup/install overhead on each tool call.
RUN npm install -g agent-browser@0.35.0 --omit=dev --loglevel=error

# libgl1/libglib2.0-0t64/libxcb1 are runtime shared libs (libGL.so.1,
# libglib-2.0/libgthread, libxcb.so.1) that opencv-python (cv2) loads. The
# slim base omits them, so the Cookbook "install realesrgan" path imports cv2
# and dies with `libxcb.so.1: cannot open shared object file` despite a clean
# pip install. Using full opencv-python (not -headless) because basicsr/gfpgan/
# facexlib/realesrgan all depend on the `opencv-python` distribution by name.
#
# libmagic1 is the shared lib (libmagic.so.1) that python-magic dlopens for
# content-based MIME sniffing in src/upload_handler.py. We install both here
# (libmagic1 + the python-magic wrapper, below) rather than in requirements.txt
# because python-magic resolves libmagic at import time: where the lib is
# absent the import can block or raise, so keeping it image-only avoids
# regressing pip/venv installs on hosts without libmagic. Debian always has the
# lib here, so the import is instant and detection actually works.

# Optional host-Docker operations use the statically built Docker CLI.
# 29.10.2 embeds Go 1.27.5, including the December stdlib security fixes.
# Checksums from download.docker.com/linux/static/stable/{x86_64,aarch64}/docker-cli_29.10.2.tgz.sha256.
ARG DOCKER_CLI_VERSION=29.10.2
ARG DOCKER_CLI_SHA256_AMD64=dad5400a24569ff4c5e2c37365016d1e77923fbcd28889af17016c5789c529f4
ARG DOCKER_CLI_SHA256_ARM64=c3d7cb4ea087a2259ff8f472a19d23ba09446a2f680ae0be8fa1ff6a5959e02b
RUN ARCH="$(dpkg --print-architecture)" \
    && case "$ARCH" in \
         amd64) DARCH=x86_64; DSHA="${DOCKER_CLI_SHA256_AMD64}" ;; \
         arm64) DARCH=aarch64; DSHA="${DOCKER_CLI_SHA256_ARM64}" ;; \
         *) echo "unsupported arch $ARCH"; exit 1 ;; \
       esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${DARCH}/docker-cli_${DOCKER_CLI_VERSION}.tgz" \
       -o /tmp/docker.tgz \
    && printf '%s  /tmp/docker.tgz\n' "$DSHA" > /tmp/docker.tgz.sha256 \
    && sha256sum -c /tmp/docker.tgz.sha256 \
    && tar -xOzf /tmp/docker.tgz bin/docker > /tmp/odysseus-docker-cli \
    && install -m 0755 /tmp/odysseus-docker-cli /usr/local/bin/docker \
    && rm -f /tmp/odysseus-docker-cli /tmp/docker.tgz /tmp/docker.tgz.sha256

WORKDIR /app

# Install Python deps first (layer cache). Optional extras (PyMuPDF AGPL, etc.)
# are opt-in so the default image stays MIT-core; see requirements-optional.txt.
ARG INSTALL_OPTIONAL=false
COPY requirements.txt requirements-optional.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_OPTIONAL" = "true" ]; then pip install --no-cache-dir -r requirements-optional.txt; fi

# python-magic powers content-based MIME sniffing in src/upload_handler.py.
# Image-only (not in requirements.txt) because it needs the libmagic1 system
# lib installed above; see the apt note near the top of this stage.
RUN pip install --no-cache-dir python-magic==0.4.27

# Pre-install the patched basicsr/gfpgan/facexlib wheels built in the
# realesrgan-wheels stage (--no-deps keeps the image lean — torch & friends are
# pulled only when realesrgan is actually installed). With these dists already
# satisfied, the Cookbook's plain `pip install realesrgan` resolves them from
# wheels instead of rebuilding the sdists that fail on Python 3.14.
COPY --from=realesrgan-wheels /wheels/ /tmp/odysseus-wheels/
RUN pip install --no-cache-dir --no-deps /tmp/odysseus-wheels/*.whl \
    && rm -rf /tmp/odysseus-wheels

# WhatsApp bridge packages, exact versions from the lock file. No install scripts.
COPY whatsapp_bridge/package.json whatsapp_bridge/package-lock.json whatsapp_bridge/.npmrc ./whatsapp_bridge/
RUN npm ci --prefix whatsapp_bridge --omit=dev --ignore-scripts --no-audit --no-fund --loglevel=error \
    && node -e "if (process.versions.node.split('.')[0] < 20) process.exit(1)" \
    && rm -rf /root/.npm

# Check gRPC's effective defaults and verify orjson/chromadb did not enter the
# image after all Python dependencies are installed.
COPY scripts/check_no_orjson.py /usr/local/bin/check-no-orjson.py
RUN python /usr/local/bin/check-ca-trust.py --system --python --grpc \
    && python /usr/local/bin/check-brotli.py --node /usr/bin/node \
    && python /usr/local/bin/check-no-orjson.py --installed

# Copy app code
COPY . .
# Require the redistribution notices in the image build context.
COPY licenses/ ./licenses/
COPY THIRD_PARTY_PROVENANCE.json ACKNOWLEDGMENTS.md ./

# Keep code and parents of image-owned state directories owned by root,
# with explicit world-readable permissions regardless of host checkout umask/ACLs.
# Pre-create writable roots so direct --user 1000:1000 also works.
# bin, .config and llama.cpp are where Cookbook runners install llama-server
# under HOME=/app, which the service user cannot create entries in.
RUN groupadd -g 1000 odysseus \
    && useradd -u 1000 -g 1000 -M -s /bin/sh -d /app odysseus \
    && chmod -R a+rX /app \
    && mkdir -p services/cache \
    && chmod 0755 /app /app/services /app/services/cache \
    && install -d -o 1000 -g 1000 data logs .ssh .local .cache .npm bin .config .agent-browser llama.cpp services/cache/search \
    && install -m 0644 .env.example .env
# CUDA JIT and Triton otherwise default to new top-level directories under
# the protected HOME. Keep their writable state in the existing cache root.
ENV HOME=/app \
    CUDA_CACHE_PATH=/app/.cache/cuda \
    TRITON_HOME=/app/.cache \
    TRITON_CACHE_DIR=/app/.cache/triton

ARG ODYSSEUS_SOURCE_COMMIT=""
ENV ODYSSEUS_SOURCE_COMMIT=${ODYSSEUS_SOURCE_COMMIT}

# Root initialization maps PUID/PGID and aligns dedicated directory roots.
# Persisted descendants need compatible ownership before startup.
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY docker/repair_ownership.py /usr/local/bin/repair-ownership.py
COPY docker/container_setup.py /usr/local/bin/container-setup.py
# Enforce explicit world-readable permissions regardless of host checkout umask
# so non-root `--user` runs can read entrypoint.sh and non-root Chromium always
# reads the managed eMudhra distrust policy.
RUN chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/repair-ownership.py /usr/local/bin/container-setup.py \
    && chmod 0644 /etc/chromium/policies/managed/odysseus-emudhra.json

EXPOSE 7000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["sh", "-c", "if [ \"${ODYSSEUS_CONTAINER_NETWORK_MODE:-}\" = \"host\" ]; then port=\"${APP_PORT:-7011}\"; host=\"${APP_BIND:-127.0.0.1}\"; case \"$host\" in \"\"|0.0.0.0) url=\"http://127.0.0.1:${port}/api/health\" ;; ::|\"[::]\") curl -fsSg --max-time 4 --noproxy \"*\" \"http://[::1]:${port}/api/health\" >/dev/null || curl -fsSg --max-time 4 --noproxy \"*\" \"http://127.0.0.1:${port}/api/health\" >/dev/null; exit $? ;; \\[*\\]) url=\"http://${host}:${port}/api/health\" ;; *:*) url=\"http://[${host}]:${port}/api/health\" ;; *) url=\"http://${host}:${port}/api/health\" ;; esac; else url=\"http://127.0.0.1:7000/api/health\"; fi; curl -fsSg --max-time 4 --noproxy \"*\" \"$url\" >/dev/null"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7000"]
