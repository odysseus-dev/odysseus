FROM python:3.12-slim-bookworm
COPY requirements.txt /opt/requirements.txt
RUN python -m pip install --only-binary=:all: --disable-pip-version-check --no-cache-dir -r /opt/requirements.txt
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /workspace/backend
USER 1000:1000
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--reload-dir", "/workspace/backend"]
