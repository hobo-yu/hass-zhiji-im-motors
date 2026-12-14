"""Authenticated HTTP views for the zhiji_im config flow.

The SMS captcha image must not be served from /config/www (that folder is
exposed at /local/ without authentication). It is kept in memory and handed
out only through a short-lived signed URL created with async_sign_path().
"""
from __future__ import annotations

from http import HTTPStatus

from aiohttp.web import Request, Response

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN

CAPTCHA_VIEW_PATH = "/api/zhiji_im/captcha/{token}"

# 单个 flow 只保留最近一张验证码；字典按 token 隔离不同并发 flow
_CAPTCHA_STORE = "captcha_images"


def store_captcha(hass: HomeAssistant, token: str, png: bytes) -> None:
    """缓存验证码图片，供签名 URL 对应的鉴权 view 读取。"""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(_CAPTCHA_STORE, {})
    # 只保留最近 8 张，防止异常情况下无限累积（验证码为敏感的一次性内容）
    if len(store) > 8:
        for old in list(store)[: len(store) - 8]:
            store.pop(old, None)
    store[token] = png


class ZhijiCaptchaView(HomeAssistantView):
    """Serve the SMS captcha PNG via a signed, authenticated URL."""

    url = CAPTCHA_VIEW_PATH
    name = "api:zhiji_im:captcha"
    # requires_auth stays True: the middleware validates the async_sign_path
    # signature on the request, so only a legitimately signed URL works.

    async def get(self, request: Request, token: str) -> Response:
        hass: HomeAssistant = request.app[KEY_HASS]
        png = hass.data.get(DOMAIN, {}).get(_CAPTCHA_STORE, {}).get(token)
        if png is None:
            return Response(status=HTTPStatus.NOT_FOUND)
        return Response(body=png, content_type="image/png")
