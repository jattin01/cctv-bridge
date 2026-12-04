# CCTV Bridge in Docker (NAS, home server, Linux box). Needs --network host so it can find cameras on the LAN.
#   docker build -t cctv-bridge .
#   docker run -d --name cctv-bridge --restart unless-stopped --network host -v cctv-bridge:/data \
#              -e CCTV_SERVER=https://<portal> -e CCTV_PAIR_CODE=123456 cctv-bridge
# Updates: build the new source and recreate the container (in-place auto-update is for installer setups).
FROM python:3.12-slim
RUN pip install --no-cache-dir "opencv-python-headless>=4.8" "numpy>=1.24" "requests>=2.31" "cryptography>=41" "psutil>=5.9" \
 && useradd --system --uid 10001 --home-dir /data bridge && mkdir -p /data && chown bridge /data
COPY cctvbridge /app/cctvbridge
COPY LICENSE /app/LICENSE
ENV CCTV_BRIDGE_HOME=/data PYTHONPATH=/app PYTHONUNBUFFERED=1
VOLUME /data
USER bridge
EXPOSE 47652
HEALTHCHECK --interval=60s --timeout=10s CMD python -c "import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:47652/api/status', headers={'Host':'localhost'}), timeout=5)"
CMD ["python", "-m", "cctvbridge", "run", "--console"]
