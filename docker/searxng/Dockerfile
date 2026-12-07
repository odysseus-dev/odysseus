# Validation only. Deploy the unmodified upstream image selected by Compose.
# Compose runs the upstream image with cap_drop: ALL and minimal init caps
# (CHOWN, SETGID, SETUID, DAC_OVERRIDE) so its entrypoint can write settings
# and refresh system trust; this validation Dockerfile does not claim or ship
# a separate non-root production image.
ARG SEARXNG_IMAGE
FROM ${SEARXNG_IMAGE} AS validation
COPY scripts/check_ca_trust.py docker/searxng/validate_image.py /opt/odysseus-trust/
COPY tests/fixtures/ca-trust/incident.json /opt/odysseus-trust/incident.json
RUN /usr/local/searxng/.venv/bin/python /opt/odysseus-trust/validate_image.py

FROM validation AS live-validation
RUN /usr/local/searxng/.venv/bin/python /opt/odysseus-trust/validate_image.py --live
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD /usr/local/searxng/.venv/bin/python -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8080/healthz', timeout=4).read(1)"
