"""实时车况推送客户端（官方 App 同款 WebSocket 通道）.

协议逆向自三方 App ImRealtimePushClient（2026-11-30 实测通过）：
- wss://m.immotors.com/capp-push-netty/ws，普通 WS 握手（无签名）
- 登录：{"operationType":"LOGIN","data":{"session":{uid,Authorization,bizType:"vcs-remote",...}}}
  成功回复 session.sessionCode=P0001
- 车况推送：data.resultCode=VH0010，data.data.categoryAll = v6 category 全量结构
- 控车结果：session.msgType=OPERATE（eventId/operateType/operateValue/resultCode）
- 心跳：8s WS ping；断线指数退避重连（2/4/8→15s 封顶）
"""
from __future__ import annotations

import asyncio
import json
import logging

import aiohttp

from homeassistant.exceptions import ConfigEntryAuthFailed

_LOGGER = logging.getLogger(__name__)

WS_URL = "wss://m.immotors.com/capp-push-netty/ws"
LOGIN_HEADERS = {"User-Agent": "IMMotors/2608031656 CFNetwork/1474 Darwin/23.0.0"}
PING_INTERVAL = 8
MAX_BACKOFF = 15


class ZhijiPushClient:
    """常驻 WebSocket 推送：到达即驱动 coordinator 刷新（轮询保留作兜底）。

    按车况自动启停：充电中/车辆启动/行驶中 → 连接；熄火且未充电 → 断开只留慢速轮询。
    """

    def __init__(self, hass, entry, coordinator, vin: str, account_id: str, token: str, store: dict,
                 decide_active=None):
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._vin = vin
        self._uid = account_id or ""
        self._token = (token or "").removeprefix("Bearer ").strip()
        self._store = store
        self._decide = decide_active  # callable(data)->bool，推送数据也会参与通道决策
        self._active = False
        self._task: asyncio.Task | None = None
        self._ws = None
        self._connected = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def set_active(self, active: bool) -> None:
        """按车况开关实时通道。"""
        if active == self._active:
            return
        self._active = active
        if active:
            _LOGGER.info("车况活跃（充电/启动/行驶），开启实时推送通道")
            self.start()
        else:
            _LOGGER.info("车况静默（熄火且未充电），关闭实时推送，仅保留慢速轮询")
            self._connected.clear()
            ws, self._ws = self._ws, None
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass

    def start(self) -> None:
        if not self._active:
            return
        if self._task is None or self._task.done():
            self._task = self._hass.async_create_task(self._run())

    async def stop(self) -> None:
        self._connected.clear()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    # ---------- 主循环：断线重连 ----------
    async def _run(self) -> None:
        attempt = 0
        while self._active:
            try:
                await self._session()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except ConfigEntryAuthFailed:
                _LOGGER.warning("推送通道鉴权被拒（token 失效），触发重新认证")
                self._connected.clear()
                self._entry.async_start_reauth(self._hass)
                return
            except Exception as e:
                self._connected.clear()
                if not self._active:
                    return
                delay = min(MAX_BACKOFF, (1 << min(3, attempt)) * 2)
                attempt += 1
                _LOGGER.info("推送通道断开（%s），%ds 后重连（第 %d 次）", e, delay, attempt)
                await asyncio.sleep(delay)

    # ---------- 单次会话 ----------
    async def _session(self) -> None:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(
                WS_URL, headers=LOGIN_HEADERS, autoping=True, heartbeat=None, proxy=None
            ) as ws:
                self._ws = ws
                login = {
                    "operationType": "LOGIN",
                    "data": {
                        "session": {
                            "topicId": "",
                            "msgFrom": "IOS",
                            "versionNumber": "3.2.1",
                            "bizType": "vcs-remote",
                            "uid": self._uid,
                            "Authorization": f"Bearer {self._token}",
                        },
                        "data": {},
                    },
                }
                await ws.send_json(login)
                ping_task = self._hass.async_create_task(self._ping_loop(ws))
                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            if not self._handle_text(msg.data):
                                return  # 鉴权失败，结束会话
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                            aiohttp.WSMsgType.CLOSING,
                        ):
                            break
                        # PONG/二进制帧忽略（心跳）
                finally:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
        self._connected.clear()

    async def _ping_loop(self, ws) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL)
            try:
                await ws.ping(b"0")
            except Exception:
                return

    # ---------- 消息处理 ----------
    def _handle_text(self, raw: str) -> bool:
        """返回 False 表示会话应结束（鉴权拒绝）。"""
        try:
            d = json.loads(raw)
        except ValueError:
            return True
        session = d.get("session") or {}
        data = d.get("data") or {}
        msg_type = str(session.get("msgType") or "")

        if msg_type == "LOGIN":
            code = str(session.get("sessionCode") or "")
            if code == "P0001":
                self._connected.set()
                _LOGGER.info("实时推送通道已连接（vcs-remote）")
                return True
            _LOGGER.warning("推送通道登录被拒(%s): %s", code, session.get("sessionMsg"))
            self._connected.clear()
            raise ConfigEntryAuthFailed(f"推送通道登录被拒: {code}")

        if str(data.get("resultCode")) == "VH0010":
            inner = data.get("data") or {}
            category_all = inner.get("categoryAll")
            vin = inner.get("vin")
            if category_all and (not vin or vin == self._vin):
                snapshot = dict(self._coordinator.data or {})
                snapshot["category"] = category_all
                snapshot["pushed"] = True
                self._coordinator.async_set_updated_data(snapshot)
                # 推送数据参与通道决策：车熄火且不充电时主动断开实时通道
                if self._decide and not self._decide(snapshot):
                    self._active = False
                    self._connected.clear()
                    _LOGGER.info("推送数据显示车辆已熄火且未充电，关闭实时通道")
                    return False
            return True

        if msg_type == "OPERATE":
            self._store["last_control"] = {
                "command": data.get("operateType"),
                "value": data.get("operateValue"),
                "push": True,
                "vin": data.get("vin"),
                "eventId": data.get("eventId"),
                "result": {"resultCode": data.get("resultCode"), "message": data.get("resultMsg")},
            }
            return True

        return True
