#!/bin/sh
set -e

# root 로 시작했으면 data 폴더를 bot 계정 소유로 맞추고, 이후 명령은 bot 계정으로 실행한다.
as_bot() {
    if [ "$(id -u)" = "0" ]; then
        setpriv --reuid=1000 --regid=1000 --clear-groups env HOME=/home/bot "$@"
    else
        "$@"
    fi
}

if [ "$(id -u)" = "0" ]; then
    mkdir -p /app/data
    chown 1000:1000 /app/data
    find /app/data -maxdepth 1 -type f -exec chown 1000:1000 {} +
fi

# 유튜브가 바뀌면 오래된 yt-dlp 는 음원을 못 가져온다. 시작할 때 최신으로 올린다.
if [ "${YTDLP_AUTO_UPDATE:-true}" = "true" ]; then
    as_bot pip install --no-cache-dir --quiet --disable-pip-version-check --upgrade "yt-dlp[default]" \
        || echo "yt-dlp 업데이트에 실패해 설치된 버전으로 실행합니다."
fi

# 다른 명령이 주어지면 그것을 실행한다. 예: docker compose run --rm bot python -m hqbot.doctor
if [ "$#" -eq 0 ]; then
    set -- python -m hqbot
fi

if [ "$(id -u)" = "0" ]; then
    exec setpriv --reuid=1000 --regid=1000 --clear-groups env HOME=/home/bot "$@"
fi
exec "$@"
