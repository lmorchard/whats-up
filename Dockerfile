FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 -s /bin/sh lmorchard

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src/ ./src/

RUN pip install --no-cache-dir . \
    && mkdir -p /data \
    && chown -R 1000:1000 /data

USER 1000:1000

ENV HOME=/home/lmorchard
ENV WHATSUP_HOST=0.0.0.0
ENV WHATSUP_PORT=8540
ENV WHATSUP_DB_PATH=/data/whatsup.db

VOLUME ["/data"]
EXPOSE 8540

CMD ["whats-up", "serve"]
