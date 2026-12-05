FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY alertca ./alertca
COPY web ./web

ENV PYTHONUNBUFFERED=1 \
    ALERTCA_DATA_DIR=/data
VOLUME ["/data"]

ENTRYPOINT ["python", "-m", "alertca", "--config", "/config/config.toml"]
CMD ["run"]
