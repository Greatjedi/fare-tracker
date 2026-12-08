FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY frontend ./frontend
COPY config.yaml .

# Non-root runtime. UID 1000 matches the first regular user on most hosts so
# the ./data bind mount stays writable.
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home app \
    && mkdir -p /app/data \
    && chown -R 1000:1000 /app
USER app

# python3 -c because python:slim ships no curl.
# Liveness = the web server answers. /api/health reports DATA freshness and
# returns 503 until the first daily check has run, which would mark a fresh
# install "unhealthy" for most of a day, so the healthcheck uses the page.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4)" || exit 1

# Bind 0.0.0.0 INSIDE the container: that is the container's own network
# namespace, not the host. docker-compose publishes it to the host as
# 127.0.0.1:8000, which is what keeps the box rule (never 0.0.0.0 on the host).
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]