FROM python:3.12-slim
RUN useradd --system --uid 10001 --home /app gap
WORKDIR /app
COPY manifest_gap.py server.py ./
COPY ui ./ui
ENV GAP_DATA=/data GAP_CONFIG=/config/hosts.json GAP_PORT=8000 PYTHONUNBUFFERED=1
RUN mkdir -p /data /config && chown gap /data
USER gap
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=4)"
CMD ["python3", "server.py"]
