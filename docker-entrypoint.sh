#!/bin/sh
set -e

# 유튜브가 바뀌면 오래된 yt-dlp 는 음원을 못 가져온다. 시작할 때 최신으로 올린다.
if [ "${YTDLP_AUTO_UPDATE:-true}" = "true" ]; then
    pip install --no-cache-dir --quiet --upgrade "yt-dlp[default]" \
        || echo "yt-dlp 업데이트에 실패해 설치된 버전으로 실행합니다."
fi

# 다른 명령이 주어지면 그것을 실행한다. 예: docker compose run --rm bot python -m hqbot.doctor
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

exec python -m hqbot
