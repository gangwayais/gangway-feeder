# Gangway AIS feeder: sends the AIS sentences your receiver hears to Gangway AIS.
# Build it from this folder (runs on linux/amd64, linux/arm64 and linux/arm/v7):
#
#   docker build -t gangway-feeder .
#   docker run -d --name gangway-feeder --restart unless-stopped \
#     -e GANGWAY_KEY=<your station key> -p 10110:10110/udp gangway-feeder
#
# Without GANGWAY_KEY the container sends nothing and stops with a message.
FROM python:3.13-alpine

LABEL org.opencontainers.image.title="Gangway AIS feeder" \
      org.opencontainers.image.description="Sends the AIS sentences your receiver hears to Gangway AIS, under your station key." \
      org.opencontainers.image.source="https://github.com/gangwayais/gangway-feeder" \
      org.opencontainers.image.url="https://gangwayais.com/stations/feed-us/" \
      org.opencontainers.image.documentation="https://github.com/gangwayais/gangway-feeder#readme" \
      org.opencontainers.image.vendor="Gangway AIS" \
      org.opencontainers.image.licenses="MIT"

# A plain user with no home and no shell; in the dialout group for serial receivers.
RUN addgroup -S gangway \
 && adduser -S -D -H -h /nonexistent -s /sbin/nologin -G gangway gangway \
 && addgroup gangway dialout

COPY gangway_feeder.py /app/gangway_feeder.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GANGWAY_UDP_LISTEN=10110 \
    GANGWAY_HEALTH_FILE=/tmp/gangway-feeder.ok

USER gangway
EXPOSE 10110/udp

# Healthy when a batch was accepted by Gangway AIS in the last 10 minutes.
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python3", "/app/gangway_feeder.py", "--health"]

ENTRYPOINT ["python3", "/app/gangway_feeder.py"]
