FROM agent-workers/modern-web-backend:1
USER root
RUN python -m pip install --only-binary=:all: --disable-pip-version-check --no-cache-dir redis==6.4.0
USER 1000:1000
WORKDIR /release
CMD ["python", "-m", "uvicorn", "main:app", "--app-dir", "/release/current/backend", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
