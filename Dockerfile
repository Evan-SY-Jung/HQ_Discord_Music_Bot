FROM python:3.13-slim

# yt-dlp 가 유튜브 서명을 풀 때 쓰는 JavaScript 런타임
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 bot
WORKDIR /app

# 시작할 때 yt-dlp 를 올릴 수 있도록 봇 계정 소유의 가상환경에 설치한다.
ENV VIRTUAL_ENV=/opt/venv PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv && chown -R bot:bot /opt/venv /app
USER bot

COPY --chown=bot:bot requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=bot:bot hqbot ./hqbot
COPY --chown=bot:bot docker-entrypoint.sh .
RUN mkdir -p /app/data

# 시작 스크립트가 data 폴더의 소유자를 맞춘 뒤 bot 계정으로 내려가서 실행한다.
# (호스트의 ./data 를 Docker 가 root 소유로 만들어도 봇이 쓸 수 있게 하기 위함)
USER root
ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
