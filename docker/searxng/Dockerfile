# Validation only. Deploy the unmodified upstream image selected by Compose.
# Compose independently sets the runtime UID/GID and drops every capability.
ARG SEARXNG_IMAGE
FROM ${SEARXNG_IMAGE} AS validation
COPY scripts/check_ca_trust.py docker/searxng/validate_image.py /opt/odysseus-trust/
COPY tests/fixtures/ca-trust/incident.json /opt/odysseus-trust/incident.json
USER 977:977
RUN /usr/local/searxng/.venv/bin/python /opt/odysseus-trust/validate_image.py

FROM validation AS live-validation
RUN /usr/local/searxng/.venv/bin/python /opt/odysseus-trust/validate_image.py --live
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD /usr/local/searxng/.venv/bin/python -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8080/healthz', timeout=4).read(1)"
