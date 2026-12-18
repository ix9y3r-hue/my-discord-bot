FROM denoland/deno:bin AS deno

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BOT_DATA_DIR=/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && command -v ffmpeg \
    && ffmpeg -version

# Copy the prebuilt Deno binary instead of downloading/installing it during
# the build; the previous installer step repeatedly timed out on Railway.
COPY --from=deno /deno /usr/local/bin/deno
RUN deno --version

# Install the matching BgUtils PO Token generator script for yt-dlp.
# It runs locally inside this container; no public token server is exposed.
RUN git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /root/bgutil-ytdlp-pot-provider \
    && cd /root/bgutil-ytdlp-pot-provider/server \
    && deno install --allow-scripts=npm:canvas --frozen

# QuickJS (quickjs-ng): a much lighter JS runtime than Deno for yt-dlp's YouTube challenge
# solver. Used only when YTDLP_JS_RUNTIME=quickjs; Deno stays the default.
ARG QJS_VERSION=v0.18.0
RUN ARCH="$(uname -m)" \
    && case "$ARCH" in aarch64|arm64) QJS=qjs-linux-aarch64 ;; *) QJS=qjs-linux-x86_64 ;; esac \
    && python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], '/usr/local/bin/qjs')" \
        "https://github.com/quickjs-ng/quickjs/releases/download/${QJS_VERSION}/${QJS}" \
    && chmod +x /usr/local/bin/qjs \
    && qjs -h | head -1

RUN mkdir -p /data

WORKDIR /app
COPY requirements.txt ./
# Change this value (or use "Clear build cache & deploy") to force a fresh yt-dlp.
ARG YTDLP_CACHE_BUST=1
RUN pip install --upgrade pip && pip install -r requirements.txt \
    && pip install --upgrade --no-cache-dir yt-dlp

# Include all runtime Python modules and the automatic join sound.
COPY main.py music_commands.py temp_voice.py youtube_cookie_monitor.py youtube_piped.py youtube_local_download.py join_sound.mp3 start.sh ./
RUN chmod +x start.sh
RUN python -m py_compile main.py music_commands.py temp_voice.py youtube_cookie_monitor.py youtube_piped.py youtube_local_download.py

EXPOSE 8080
# Start the PO Token provider on loopback only, then start the Discord bot.
# yt-dlp's BgUtils plugin connects to http://127.0.0.1:4416.
CMD ["sh", "/app/start.sh"]
