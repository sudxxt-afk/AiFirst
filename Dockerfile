FROM python:3.12-slim

WORKDIR /app
COPY app ./app

# Token and settings come from the environment, never from the image.
# Mount the exchange folder with stocks.csv, state and logs as volumes.
ENV STATUS_HOST=0.0.0.0 \
    STATUS_PORT=8080 \
    CSV_PATH=/exchange/stocks.csv \
    STATE_PATH=/data/state.json \
    LOG_PATH=/data/logs/service.log

EXPOSE 8080
VOLUME ["/exchange", "/data"]

HEALTHCHECK --interval=1m --timeout=5s \
  CMD python3 -c "import urllib.request,sys; d=urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4).read(); sys.exit(0 if b'\"ok\": true' in d else 1)"

CMD ["python3", "-m", "app"]
