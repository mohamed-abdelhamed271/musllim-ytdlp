FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git curl ca-certificates build-essential unzip \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Deno JS runtime for yt-dlp EJS challenge solving (yt-dlp auto-detects it)
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

# bgutil PO-token provider (HTTP sidecar, started by the CMD below)
RUN git clone --single-branch --branch 2.0.2 --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil-ytdlp-pot-provider \
    && cd /opt/bgutil-ytdlp-pot-provider/server && npm ci && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 10000

CMD ["sh", "-c", "node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --port 4416 & exec gunicorn --bind 0.0.0.0:${PORT:-10000} --timeout 180 app:app"]
