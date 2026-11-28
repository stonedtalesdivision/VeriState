FROM docker:27-cli AS docker-cli

FROM python:3.11-slim

WORKDIR /app

# Copy only the Docker CLI binary so VeriState can invoke sandbox runs via the restricted docker-proxy
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY sdk/ ./sdk/

RUN groupadd -g 10001 veristate \
    && useradd -u 10001 -g 10001 -m -s /usr/sbin/nologin veristate \
    && mkdir -p /data \
    && chown -R 10001:10001 /app /data

USER 10001:10001

ENV VERISTATE_DB_PATH=/data/veristate.db \
    VERISTATE_VERIFY_MODE=docker \
    VERISTATE_SANDBOX_IMAGE=python:3.11-slim \
    PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
