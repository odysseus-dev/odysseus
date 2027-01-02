FROM docker:29-cli AS cli
FROM python:3.12-slim-bookworm
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /opt/agent-workers
COPY requirements.txt ./
RUN python -m venv .venv && .venv/bin/pip install --no-cache-dir -r requirements.txt && docker compose version
COPY . .
RUN chmod 755 worker apps && mkdir -p apps/custom && chmod 700 apps/custom
CMD [".venv/bin/python", "portable.py"]
