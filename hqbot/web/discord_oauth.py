"""디스코드 로그인(OAuth2). 사용자 확인(identify)만 요청하고, 서버 멤버 여부는 봇이 직접 확인한다."""

from __future__ import annotations

from typing import Any, Callable
from urllib.parse import urlencode

import aiohttp

API = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
TIMEOUT = aiohttp.ClientTimeout(total=15)


class OAuthError(Exception):
    """로그인 과정에서 디스코드가 거절하거나 응답하지 않은 경우."""


class DiscordOAuth:
    def __init__(
        self,
        session: Callable[[], aiohttp.ClientSession],
        client_id: Callable[[], int | None],
        client_secret: str,
        redirect_uri: str,
    ) -> None:
        self._session = session
        self._client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri

    def authorize_url(self, state: str) -> str:
        query = urlencode(
            {
                "client_id": self._client_id(),
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": "identify",
                "state": state,
                "prompt": "none",  # 이미 허용한 적이 있으면 묻지 않고 바로 넘어간다
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    async def exchange_code(self, code: str) -> str:
        """로그인 후 받은 코드를 접근 토큰으로 바꾼다."""
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }
        auth = aiohttp.BasicAuth(str(self._client_id()), self._client_secret)
        try:
            async with self._session().post(f"{API}/oauth2/token", data=data, auth=auth, timeout=TIMEOUT) as resp:
                body = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise OAuthError(f"토큰 요청 실패: {exc}") from exc
        if resp.status != 200 or not isinstance(body, dict) or "access_token" not in body:
            error = body.get("error") if isinstance(body, dict) else None
            raise OAuthError(f"토큰 요청 거절 (HTTP {resp.status}, {error})")
        return str(body["access_token"])

    async def fetch_user(self, access_token: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            async with self._session().get(f"{API}/users/@me", headers=headers, timeout=TIMEOUT) as resp:
                body = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise OAuthError(f"사용자 정보 요청 실패: {exc}") from exc
        if resp.status != 200 or not isinstance(body, dict) or "id" not in body:
            raise OAuthError(f"사용자 정보 요청 거절 (HTTP {resp.status})")
        return body


def avatar_url(user: dict[str, Any]) -> str:
    """OAuth 로 받은 사용자 정보의 프로필 사진 주소."""
    user_id = int(user["id"])
    avatar = user.get("avatar")
    if avatar:
        ext = "gif" if str(avatar).startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.{ext}?size=128"
    return f"https://cdn.discordapp.com/embed/avatars/{(user_id >> 22) % 6}.png"
