"""MQTT 主 / 云端备 双链路封装 + 局域网状态缓存。

职责：
- 管理 ImMqttClient 生命周期；
- 周期轮询车机本地状态（空调/座椅/遮阳帘/音乐/导航）写入缓存；
- 订阅推送（导航/音乐进度/遮阳帘状态等）实时更新缓存；
- 控制指令：MQTT 在线走 MQTT（毫秒级）；座椅等支持云端的指令可回落 control3。
  空调在车辆下电且 MQTT 断开时，主驾基础开关/设温回落云端 RMT_AC；
  车辆启动时云端不能切实控车，因此不使用云端兜底。

所有实体通过 add_listener 注册回调，缓存变化即刷新状态。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from .const import (
    AC_OFF,
    AC_ON,
    MASSAGE_POS,
    SEAT_BITMASK,
    SEAT_HEATING_CMD,
    SEAT_VENT_CMD,
)
from .mqtt_client import ImMqttClient

_LOGGER = logging.getLogger(__name__)

AC_POS = {"left": "0", "right": "1", "rear": "09"}
SEAT_POS = {
    "driver": "0",
    "passenger": "1",
    "rear_left": "2",
    "rear_right": "3",
    "third_left": "05",
    "third_right": "06",
}

# 云座椅位码（三排云端不支持）
CLOUD_SEAT = {
    "driver": SEAT_BITMASK["driver"],
    "passenger": SEAT_BITMASK["passenger"],
    "rear_left": SEAT_BITMASK["rear_left"],
    "rear_right": SEAT_BITMASK["rear_right"],
}
CLOUD_SEAT_LEVEL = {"off": 0, "low": 1, "mid": 2, "high": 3}

POLL_FAST = 10      # 空调轮询间隔（秒）
POLL_SLOW = 30      # 座椅/遮阳帘/音乐/按摩/加速度
STALE_RECONNECT = 90  # started 但未连接未注册持续多久后强制重建（秒）

# 车机会高频推送这些实时量（加速度实测每秒几十帧）。若每帧都 _notify()
# 全部实体，会瞬间写爆 recorder 并把 HA 前端 WebSocket 挤出 4096 条待发消息。
# 数据照常写入缓存，但实体刷新最多每秒一次。
HIGH_FREQ_PUSH = {
    "positionChanged",
    "subscribeAccelerationValueWithX",
    "subscribeAccelerationValueWithY",
    "volumeChanged",
}
HIGH_FREQ_NOTIFY_INTERVAL = 1.0

_POS_SEAT = {v: k for k, v in MASSAGE_POS.items()}


def _pick_num(payload: Any):
    """从报文里挖第一个数值（车端同类数据字段名不统一，逐层兜）。"""
    if isinstance(payload, dict):
        for k in ("value", "accelerationValue", "accValue", "x", "y", "acc", "volume", "data"):
            v = payload.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str):
                try:
                    return float(v)
                except ValueError:
                    pass
            elif isinstance(v, dict):
                r = _pick_num(v)
                if r is not None:
                    return r
    return None


def _truthy(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("1", "on", "true", "open", "enabled"):
        return True
    if s in ("0", "off", "false", "close", "disabled"):
        return False
    return None


class ImLink:
    def __init__(self, hass, store: dict, host: str, mac: str | None = None):
        self.hass = hass
        self.store = store
        self.vin = store["vin"]
        self._client = ImMqttClient(hass, host, store["vin"], mac=mac)
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None
        self._stopped = False

        # ---- 状态缓存 ----
        self.ac: dict[str, dict] = {
            p: {"temp": None, "auto": None, "fan": None, "wind": None}
            for p in ("left", "right", "rear")
        }
        self.ac_power: bool | None = None
        self.seats: dict[str, dict] = {
            s: {"heat": None, "vent": None} for s in SEAT_POS
        }
        self.music: dict = {
            "title": None,
            "artist": None,
            "album": None,
            "collect": None,
            "cover": None,
            "play_state": None,
            "play_state_desc": None,
            "position_ms": 0,
            "duration_ms": 0,
            "audio_id": None,
            "cp_id": None,
            "is_live": None,
        }
        self.shade: dict = {
            "front": {"pct": None, "status": None},
            "rear": {"pct": None, "status": None},
        }
        self.navi: dict = {
            "status": None,
            "guide": None,
            "destination": None,
            "updated": None,
        }
        # ---- 座椅按摩（四座）：on=总开关，body=部位，mode=模式，strength=力度，stone=热石 ----
        self.massage: dict[str, dict] = {
            s: {"on": None, "body": None, "mode": None, "strength": None, "stone": None}
            for s in MASSAGE_POS
        }
        # 运行时从车机拉到的部位/模式/力度表；拉不到时实体用 const 里的兜底表
        self.massage_tables: dict[str, dict] = {}
        # ---- 车机实时数据（vehicleinfo / volume / music 域）----
        self.accel: dict = {"x": None, "y": None, "updated": None}
        self.volume: dict = {"level": None, "muted": None, "min": None, "max": None, "updated": None}
        self.veh_mode: dict = {"super_eco": None, "updated": None}
        self.lyric: dict = {"text": None, "audio_id": None, "updated": None}
        self._lyric_fetch_task: asyncio.Task | None = None  # 切歌后补拉歌词的任务
        self.last_via: str | None = None  # 最近一次控制链路 mqtt/cloud
        self._degraded_until = 0.0  # 指令失败后短期降级（车机睡眠时避免每条指令都等超时）
        self._last_probe = 0.0  # 上次地址探测时间
        # 假离线自愈：available 因 120s 无报文变 False 时，TCP 往往仍连着。
        # 定期发 keepalive 维持时间戳，避免「越离线越不发报文」死锁；连续失败则强制重连。
        self._last_keepalive = 0.0
        self._keepalive_misses = 0
        # 「started 但未连接/未注册」卡死检测：paho loop 在跑但链路已断、
        # 地址又没变时，心跳和地址重探都不会触发，会永久停在这个中间态。
        self._stale_since = 0.0
        # available 翻转检测：_on_link_state(True) 在 TCP 刚连上时触发，早于注册应答，
        # 那一刻 available 仍为 False，实体会写入 unavailable；注册成功后 available
        # 变 True 却没有 notify（轮询可能返回空、无推送），实体就一直卡在灰。
        # 每轮检测翻转，主动通知实体刷新。
        self._last_available = False
        self._last_highfreq_notify = 0.0  # 高频推送的实体刷新节流
        # True = 多车路由协调器独占管理本链路的 start/stop/set_host。
        # 此时轮询循环只做数据查询和心跳，绝不碰连接生命周期，避免并发重复建连。
        self.managed_by_router = False
        self._tables_loaded = False  # 按摩部位/模式表是否已从车机拉过
        self._tables_loading = False  # 拉取中（多实体同时触发时去重）

        # 推送订阅
        for fn in (
            "positionChanged",
            "currentSongChanged",
            "playStatusChanged",
            "naviGuideInfoChanged",
            "navigationStatus",
            "sunroofShade",
            "sunroofRearShade",
            "sunroofPercentage",
            "sunroofRearPercentage",
            "getTemperature",
            "getACStatus",
            "getAUTOStatus",
            "getWindSize",
            # 车机主动推送：加速度 / 音量 / 超级节能 / 歌词 / 按摩
            "subscribeAccelerationValueWithX",
            "subscribeAccelerationValueWithY",
            "volumeChanged",
            "carDeviceModeChanged",
            "currentSongLyric",
            "seatMassageSwitch",
            "heatStoneMassage",
        ):
            self._client.add_listener(fn, self._make_push_handler(fn))

        self._client.add_state_listener(self._on_link_state)

    # ---------- 生命周期 ----------
    async def async_start(self, connect: bool = True) -> None:
        """启动链路。connect=True 时立即连 MQTT；多车路由模式下传 False，
        只起慢轮询循环，由 MqttRoutingManager 探测到 VIN 后再统一连接。"""
        if connect:
            host = await self.hass.async_add_executor_job(self._resolve_host)
            if host and host != self._client.host:
                self._client.host = host
            self._client.start()
        if self._task is None:
            self._task = self.hass.async_create_task(self._refresh_loop())

    def _candidates(self) -> list[str]:
        """车机 8883 候选地址：配置值优先，其次 mDNS 名，最后热点网关。"""
        out: list[str] = []
        for h in (
            self._client.host,
            "immotors.lan",
            "192.168.100.1",
        ):
            if h and h not in out:
                out.append(h)
        return out

    def _resolve_host(self) -> str | None:
        """按候选顺序 TCP 探测 8883，返回第一个可连地址（executor 内执行）。"""
        import socket

        for h in self._candidates():
            try:
                with socket.create_connection((h, self._client.port), timeout=0.8):
                    if h != self._client.host:
                        _LOGGER.info("IM 车机地址探测：%s 可达", h)
                    return h
            except OSError:
                continue
        return None

    async def async_stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            self._task = None
        await self.hass.async_add_executor_job(self._client.stop)
        self._listeners.clear()

    # ---------- 由路由协调器调用的生命周期操作（唯一入口） ----------
    async def async_reconnect(self) -> None:
        """在路由协调器的锁内重建链路，轮询循环不得直接调用。"""
        c = self._client
        await self.hass.async_add_executor_job(c.stop)
        await self.hass.async_add_executor_job(c.start)
        self._stale_since = 0.0
        self._degraded_until = 0.0
        self._keepalive_misses = 0
        self._notify()

    async def async_switch_host(self, host: str) -> None:
        """切换车机地址；在路由协调器的锁内调用。"""
        c = self._client
        if c.host != host:
            await self.hass.async_add_executor_job(c.set_host, host)
        if not c._started:
            await self.hass.async_add_executor_job(c.start)
        self._stale_since = 0.0
        self._degraded_until = 0.0
        self._notify()

    @property
    def available(self) -> bool:
        if time.time() < self._degraded_until:
            return False
        return self._client.available

    @property
    def mac(self) -> str:
        return self._client.mac

    @property
    def usage_mode(self) -> int | None:
        """当前整车使用模式：1=下电，2=预约/整备，3=启动。"""
        coordinator = self.store.get("coordinator")
        data = getattr(coordinator, "data", None) or {}
        cat = data.get("category") or {}
        basic = cat.get("basic") or {}
        value = basic.get("usgMd", cat.get("usgMd"))
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def cloud_ac_available(self) -> bool:
        """云端远程空调仅在车辆下电/整备时可用。"""
        return self.usage_mode in (1, 2)

    # ---------- 监听 ----------
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def _remove():
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("IM 状态监听回调异常", exc_info=True)

    def _on_link_state(self, ok: bool) -> None:
        _LOGGER.info("IM MQTT 通道状态: %s", "在线" if ok else "离线（控制回落云端）")
        if ok and not self._tables_loaded:
            self._tables_loaded = True
            # 回调可能在 MQTT 线程，用 add_job 调度到事件循环
            self.hass.add_job(self.async_load_massage_tables)
        self._notify()

    # ---------- 推送处理 ----------
    def _make_push_handler(self, fn: str):
        def _handler(payload: Any) -> None:
            self._apply_push(fn, payload)

        return _handler

    def _apply_push(self, fn: str, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        changed = False
        try:
            if fn == "positionChanged":
                pos = payload.get("positionMs")
                if pos is not None:
                    self.music["position_ms"] = pos
                    changed = True
            elif fn == "currentSongChanged":
                changed = self._apply_song(payload) or changed
            elif fn == "playStatusChanged":
                if payload.get("playState") is not None:
                    self.music["play_state"] = payload["playState"]
                    changed = True
            elif fn == "naviGuideInfoChanged":
                self.navi["guide"] = payload
                self.navi["status"] = payload.get("naviStatus") or self.navi["status"]
                self.navi["updated"] = time.time()
                changed = True
            elif fn == "navigationStatus":
                self.navi["status"] = payload.get("naviStatus") or self.navi["status"]
                self.navi["updated"] = time.time()
                changed = True
            elif fn in ("sunroofShade", "sunroofRearShade", "sunroofPercentage", "sunroofRearPercentage"):
                side = "rear" if "Rear" in fn else "front"
                if "Percentage" in fn:
                    v = payload.get("value")
                    try:
                        self.shade[side]["pct"] = int(v)
                        changed = True
                    except (TypeError, ValueError):
                        pass
                else:
                    v = payload.get("value")
                    if v is not None:
                        self.shade[side]["status"] = v
                        changed = True
            elif fn in ("getTemperature", "getACStatus", "getAUTOStatus", "getWindSize"):
                self._apply_ac_query(fn, payload)
                changed = True
            elif fn in ("subscribeAccelerationValueWithX", "subscribeAccelerationValueWithY"):
                v = _pick_num(payload)
                if v is not None:
                    self.accel["x" if fn.endswith("X") else "y"] = v
                    self.accel["updated"] = time.time()
                    changed = True
            elif fn == "volumeChanged":
                lv = payload.get("value", payload.get("volume"))
                try:
                    self.volume["level"] = int(float(lv))
                    self.volume["updated"] = time.time()
                    changed = True
                except (TypeError, ValueError):
                    pass
                mute = payload.get("mute", payload.get("muted"))
                if mute is not None:
                    self.volume["muted"] = _truthy(mute)
                    changed = True
            elif fn == "carDeviceModeChanged":
                if "isSuperECO" in payload:
                    self.veh_mode["super_eco"] = _truthy(payload.get("isSuperECO"))
                    self.veh_mode["updated"] = time.time()
                    changed = True
            elif fn == "currentSongLyric":
                txt = payload.get("lyric") or payload.get("value")
                if isinstance(txt, str):
                    # 车机既然推了歌词，取消正在进行的补拉任务，避免重复请求
                    if self._lyric_fetch_task and not self._lyric_fetch_task.done():
                        self._lyric_fetch_task.cancel()
                    self.lyric["text"] = txt
                    self.lyric["audio_id"] = payload.get("audioId")
                    self.lyric["updated"] = time.time()
                    changed = True
            elif fn in ("seatMassageSwitch", "heatStoneMassage"):
                seat = _POS_SEAT.get(str(payload.get("position", "")))
                if seat:
                    key = "on" if fn == "seatMassageSwitch" else "stone"
                    val = _truthy(payload.get("value"))
                    if val is not None:
                        self.massage[seat][key] = val
                        changed = True
        except Exception:  # noqa: BLE001
            _LOGGER.debug("IM 推送解析异常(%s)", fn, exc_info=True)
        if changed:
            if fn in HIGH_FREQ_PUSH:
                # 高频实时量：缓存马上更新，实体刷新限频，避免刷爆 recorder/前端
                now = time.monotonic()
                if now - self._last_highfreq_notify >= HIGH_FREQ_NOTIFY_INTERVAL:
                    self._last_highfreq_notify = now
                    self._notify()
            else:
                self._notify()

    def _apply_song(self, payload: dict) -> bool:
        """解析 currentSongChanged 报文（车端真实字段：singer 列表 / collectName / cover / duration）。"""
        if not isinstance(payload, dict):
            return False
        changed = False
        simple = (
            ("title", "title"),
            ("play_state", "playState"),
            ("audio_id", "audioId"),
            ("cover", "cover"),
            ("collect", "collectName"),
            ("album", "albumName"),
            ("cp_id", "cpId"),
            ("is_live", "isLive"),
        )
        for dst, src in simple:
            if payload.get(src) is not None:
                if self.music.get(dst) != payload[src]:
                    self.music[dst] = payload[src]
                    changed = True
        # 切歌后旧歌词立即失效，避免把上一首歌的整首歌词配到新封面上。
        # 车机切歌只推 currentSongChanged，不推 currentSongLyric；且切歌瞬间
        # currentSongLyric 接口会短暂返回空。因此主动延迟补拉，直到拿到与当前
        # audioId 一致的非空歌词（详见 _async_fetch_lyric）。
        new_audio_id = payload.get("audioId")
        if new_audio_id is not None and str(new_audio_id) != str(self.lyric.get("audio_id")):
            if self.lyric.get("text") is not None:
                self.lyric["text"] = None
                self.lyric["audio_id"] = None
                self.lyric["updated"] = time.time()
                changed = True
            self._schedule_lyric_fetch(str(new_audio_id))
        # 歌手：singer 是 [{"id":..,"name":..}]，也可能直接给字符串
        singer = payload.get("singer")
        if singer is not None:
            if isinstance(singer, list):
                name = "、".join(
                    str(x.get("name")) for x in singer if isinstance(x, dict) and x.get("name")
                )
            else:
                name = str(singer)
            if name and self.music.get("artist") != name:
                self.music["artist"] = name
                changed = True
        for dst, src in (("duration_ms", "duration"), ("position_ms", "position")):
            if payload.get(src) is not None:
                try:
                    self.music[dst] = int(payload[src])
                    changed = True
                except (TypeError, ValueError):
                    pass
        if payload.get("playState_desc") and self.music.get("play_state_desc") != payload["play_state_desc"]:
            self.music["play_state_desc"] = payload["playState_desc"]
            changed = True
        return changed

    def _schedule_lyric_fetch(self, audio_id: str) -> None:
        """切歌后调度歌词补拉（可多次调用，旧的会被取消，只保留最新一首）。"""
        if self._lyric_fetch_task and not self._lyric_fetch_task.done():
            self._lyric_fetch_task.cancel()
        if not self.hass:
            return
        self._lyric_fetch_task = self.hass.async_create_task(
            self._async_fetch_lyric(audio_id)
        )

    async def _async_fetch_lyric(self, audio_id: str) -> None:
        """主动补拉当前曲目歌词。

        车机切歌只推 currentSongChanged，不推 currentSongLyric；切歌瞬间
        currentSongLyric 接口会短暂返回空。这里按递增延迟重试若干次，直到拿到
        非空且 audioId 与当前曲目一致的歌词，避免把上一首的歌词配到新歌曲上。
        """
        # 切歌后歌词接口需要一点时间才就绪，第一次稍等再取
        for delay in (1.2, 2.0, 3.0, 4.0, 5.0, 6.0):
            await asyncio.sleep(delay)
            if self._stopped:
                return
            # 期间又切了歌：让更新一首的任务接管，本任务放弃
            if str(self.music.get("audio_id")) != str(audio_id):
                return
            try:
                r = await self.hass.async_add_executor_job(
                    lambda: self._client.request_sync(
                        "currentSongLyric", "music", {"method": "get"}, timeout=1.2
                    )
                )
            except Exception:  # noqa: BLE001
                continue
            data = (r or {}).get("data") if isinstance(r, dict) else None
            if not isinstance(data, dict):
                continue
            txt = data.get("lyric") or data.get("value")
            lid = data.get("audioId")
            if not isinstance(txt, str) or not txt.strip():
                continue
            # 车机可能返回上一首的歌词，audioId 不一致就丢弃继续等
            if lid is not None and str(lid) != str(audio_id):
                continue
            self.lyric["text"] = txt
            self.lyric["audio_id"] = lid if lid is not None else audio_id
            self.lyric["updated"] = time.time()
            self._notify()
            return

    def _apply_ac_query(self, fn: str, payload: dict) -> None:
        pos = str(payload.get("position") or "")
        zone = next((z for z, p in AC_POS.items() if p == pos), None)
        value = payload.get("value")
        if fn == "getACStatus":
            self.ac_power = str(value).lower() in ("on", "1", "true")
        elif zone is None:
            return
        elif fn == "getTemperature":
            try:
                self.ac[zone]["temp"] = float(value)
            except (TypeError, ValueError):
                pass
        elif fn == "getAUTOStatus":
            self.ac[zone]["auto"] = str(value).lower() in ("on", "1", "true")
        elif fn == "getWindSize":
            self.ac[zone]["fan"] = value
        elif fn == "getWindDirection":
            self.ac[zone]["wind"] = value
            if zone in ("left", "right"):
                # 前排风向与风量一样共用一套出风口
                self.ac["left"]["wind"] = value
                self.ac["right"]["wind"] = value

    # ---------- 周期轮询 ----------
    async def _refresh_loop(self) -> None:
        await asyncio.sleep(3)
        round_no = 0
        while not self._stopped:
            try:
                avail = self.available
                if avail != self._last_available:
                    self._last_available = avail
                    _LOGGER.info("IM MQTT available 变化：%s，通知实体刷新", "在线" if avail else "离线")
                    self._notify()
                if avail:
                    data = await self.hass.async_add_executor_job(self._poll_once)
                    if data:
                        self._apply_poll(data)
                        self._notify()
                    round_no += 1
                    if not self.massage_tables:
                        # 首次连上时 _on_link_state 可能早于注册完成，这里兜底重试
                        await self.async_load_massage_tables()
                    if round_no % 6 == 0:  # 约 60s 一次慢轮询
                        slow = await self.hass.async_add_executor_job(self._poll_slow)
                        if slow:
                            self._apply_slow(slow)
                            self._notify()
                else:
                    # available=False：区分「假离线」（TCP 仍连着但 120s 无报文）
                    # 和「真断线」（TCP/注册已断）。前者发心跳打破死锁。
                    now = time.time()
                    c = self._client
                    if c.linked:
                        # 假离线：定期轻量心跳维持时间戳，让 available 能自愈
                        if now - self._last_keepalive >= POLL_SLOW:
                            self._last_keepalive = now
                            ok = await self.hass.async_add_executor_job(
                                c.keepalive, 2.0
                            )
                            if ok:
                                if self._keepalive_misses:
                                    _LOGGER.info("IM MQTT 心跳恢复，链路重新在线")
                                self._keepalive_misses = 0
                                self._notify()
                            else:
                                self._keepalive_misses += 1
                                # 连续 3 次 (约 90s) 无应答：TCP 半开/车机假死。
                                # 单连接模式自己重建；多车路由模式交给协调器 heal，
                                # 避免两边同时 stop/start 造成重复建连互踢。
                                if self._keepalive_misses >= 3:
                                    self._keepalive_misses = 0
                                    if not self.managed_by_router:
                                        _LOGGER.warning(
                                            "IM MQTT 心跳连续 3 次无应答，强制重连 %s",
                                            c.host,
                                        )
                                        await self.async_reconnect()
                    elif self.managed_by_router:
                        # 多车路由模式：连接生命周期完全由 MqttRoutingManager 负责。
                        # 这里只清掉心跳计数，绝不能 set_host/start/stop。
                        self._keepalive_misses = 0
                    else:
                        # 单连接模式（无路由）：真断线时自己重探候选地址。
                        self._keepalive_misses = 0
                        if c._started:
                            if not self._stale_since:
                                self._stale_since = now
                            elif now - self._stale_since >= STALE_RECONNECT:
                                _LOGGER.warning(
                                    "IM MQTT 链路 started 但未连接未注册超过 %ds，强制重建 %s",
                                    STALE_RECONNECT, c.host,
                                )
                                await self.async_reconnect()
                        else:
                            self._stale_since = 0.0
                        if now - self._last_probe > 120:
                            self._last_probe = now
                            host = await self.hass.async_add_executor_job(self._resolve_host)
                            if host and host != c.host:
                                await self.hass.async_add_executor_job(
                                    c.set_host, host
                                )
                                self._stale_since = 0.0
                                self._degraded_until = 0
                                self._notify()
                            elif host and not c._started:
                                # 地址没变但链路已停，重新拉起
                                await self.hass.async_add_executor_job(c.start)
                                self._stale_since = 0.0
                                self._degraded_until = 0
                                self._notify()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.debug("IM MQTT 轮询异常", exc_info=True)
            await asyncio.sleep(POLL_FAST)

    def _poll_once(self) -> dict:
        """同步批量查询（executor 内）。只查关键项，控制往返开销。"""
        out: dict = {}
        c = self._client
        r = c.ac_get("getACStatus", timeout=1.2)
        if r and r.get("ret") == 0 and isinstance(r.get("data"), dict):
            out["ac_power"] = r["data"].get("value")
        for zone, pos in AC_POS.items():
            r = c.ac_get("getTemperature", pos, timeout=1.2)
            if r and isinstance(r.get("data"), dict):
                out[f"temp_{zone}"] = r["data"].get("value")
        # 前排风机/ AUTO 共用一套（pos=1 独立查询车端不支持 ret=5）
        r = c.ac_get("getWindSize", "0", timeout=1.2)
        if r and isinstance(r.get("data"), dict):
            out["fan_left"] = r["data"].get("value")
            out["fan_right"] = r["data"].get("value")
        r = c.ac_get("getAUTOStatus", "0", timeout=1.2)
        if r and isinstance(r.get("data"), dict):
            out["auto_left"] = r["data"].get("value")
            out["auto_right"] = r["data"].get("value")
        # 风向：前排共用（同风量），后排独立
        r = c.ac_get("getWindDirection", "0", timeout=1.2)
        if r and isinstance(r.get("data"), dict):
            out["wind_left"] = r["data"].get("value")
            out["wind_right"] = r["data"].get("value")
        r = c.ac_get("getWindDirection", "09", timeout=1.2)
        if r and isinstance(r.get("data"), dict):
            out["wind_rear"] = r["data"].get("value")
        # 后排风量/ AUTO 走 acVolumeRear + 大写 GET
        r = c.ac_get("acVolumeRear", "09", timeout=1.2, method="GET")
        if r and isinstance(r.get("data"), dict):
            out["fan_rear"] = r["data"].get("value")
        r = c.ac_get("getAUTOStatus", "09", timeout=1.2)
        if r and isinstance(r.get("data"), dict):
            out["auto_rear"] = r["data"].get("value")
        return out

    def _apply_poll(self, out: dict) -> None:
        if "ac_power" in out and out["ac_power"] is not None:
            self.ac_power = str(out["ac_power"]).lower() in ("on", "1", "true")
        for zone in AC_POS:
            t = out.get(f"temp_{zone}")
            if t is not None:
                try:
                    self.ac[zone]["temp"] = float(t)
                except (TypeError, ValueError):
                    pass
            if f"fan_{zone}" in out:
                self.ac[zone]["fan"] = out[f"fan_{zone}"]
            if f"wind_{zone}" in out:
                self.ac[zone]["wind"] = out[f"wind_{zone}"]
            if f"auto_{zone}" in out:
                self.ac[zone]["auto"] = str(out[f"auto_{zone}"]).lower() in (
                    "on",
                    "1",
                    "true",
                )

    async def async_poll_seats(self) -> None:
        """座椅/遮阳帘/音乐按需低频查询。"""
        if not self.available:
            return
        data = await self.hass.async_add_executor_job(self._poll_slow)
        if data:
            self._apply_slow(data)
            self._notify()

    def _poll_slow(self) -> dict:
        out: dict = {}
        c = self._client
        for seat, pos in SEAT_POS.items():
            for kind, fn in (("heat", "getSeatHeat"), ("vent", "getSeatVentilation")):
                r = c.request_sync(
                    fn, "seat", {"method": "GET", "position": pos}, timeout=1.0
                )
                if r and isinstance(r.get("data"), dict):
                    out[f"{seat}_{kind}"] = r["data"].get("value")
        for side, pct_fn, st_fn in (
            ("front", "sunroofPercentage", "sunroofShade"),
            ("rear", "sunroofRearPercentage", "sunroofRearShade"),
        ):
            r = c.request_sync(pct_fn, "carbody", {"method": "GET"}, timeout=1.0)
            if r and isinstance(r.get("data"), dict):
                out[f"{side}_pct"] = r["data"].get("value")
            r = c.request_sync(st_fn, "carbody", {"method": "GET"}, timeout=1.0)
            if r and isinstance(r.get("data"), dict):
                out[f"{side}_status"] = r["data"].get("value")
        r = c.request_sync("currentSongChanged", "music", {"method": "GET"}, timeout=1.0)
        if r and isinstance(r.get("data"), dict):
            out["song"] = r["data"]
        r = c.request_sync("navigationStatus", "navigation", {"method": "get"}, timeout=1.0)
        if r and isinstance(r.get("data"), dict):
            out["navi"] = r["data"]
        # destinationInfo 必须用大写 GET：小写会被车端路由到错误的 getter。
        # 返回 totalDist / remainDist / remainRouteTime / arrivalTime / poi。
        r = c.request_sync("destinationInfo", "navigation", {"method": "GET"}, timeout=1.0)
        if r and isinstance(r.get("data"), dict):
            out["destination"] = r["data"]
        # 歌词（当前播放曲目）
        r = c.request_sync("currentSongLyric", "music", {"method": "get"}, timeout=0.8)
        if r and isinstance(r.get("data"), dict):
            txt = r["data"].get("lyric") or r["data"].get("value")
            if isinstance(txt, str):
                out["lyric"] = txt
                out["lyric_audio_id"] = r["data"].get("audioId")
        # 车机实时数据：X/Y 加速度、音量、超级节能
        for fn, key in (("getAccelerationValueWithX", "acc_x"), ("getAccelerationValueWithY", "acc_y")):
            r = c.request_sync(fn, "vehicleinfo", {"method": "get"}, timeout=0.8)
            if r and isinstance(r.get("data"), dict):
                v = _pick_num(r["data"])
                if v is not None:
                    out[key] = v
        # 音量：车端只认大写 GET（小写报 method is not supported），返回 volume/min/max
        r = c.request_sync("volumeChanged", "volume", {"method": "GET"}, timeout=0.8)
        if r and isinstance(r.get("data"), dict):
            d = r["data"]
            lv = d.get("value", d.get("volume"))
            try:
                out["volume"] = int(float(lv))
            except (TypeError, ValueError):
                pass
            if d.get("max") is not None:
                out["vol_max"] = d["max"]
            if d.get("min") is not None:
                out["vol_min"] = d["min"]
            if "mute" in d or "muted" in d:
                out["muted"] = _truthy(d.get("mute", d.get("muted")))
        r = c.request_sync("carDeviceModeChanged", "vehicleinfo", {"method": "GET"}, timeout=0.8)
        if r and isinstance(r.get("data"), dict) and "isSuperECO" in r["data"]:
            out["super_eco"] = _truthy(r["data"].get("isSuperECO"))
        # 座椅按摩（四座）
        out.update(self._poll_massage())
        return out

    def _poll_massage(self, only: str | None = None) -> dict:
        """查按摩状态。only 指定单座时只查该座（控制后立即回读用）。"""
        out: dict = {}
        c = self._client
        seats = {only: MASSAGE_POS[only]} if only in MASSAGE_POS else MASSAGE_POS
        for seat, pos in seats.items():
            try:
                r = c.request_sync(
                    "seatMassageSwitch", "seat", {"method": "GET", "position": pos},
                    timeout=0.7, match={"position": pos},
                )
                if r and isinstance(r.get("data"), dict):
                    on = _truthy(r["data"].get("value"))
                    if on is not None:
                        out[f"m_{seat}_on"] = on
                r = c.request_sync(
                    "heatStoneMassage", "seat", {"method": "GET", "position": pos},
                    timeout=0.7, match={"position": pos},
                )
                if r and isinstance(r.get("data"), dict):
                    st = _truthy(r["data"].get("value"))
                    if st is not None:
                        out[f"m_{seat}_stone"] = st
                r = c.request_sync(
                    "getSeatMassageBody", "seat", {"method": "get", "position": pos},
                    timeout=0.7, match={"position": pos},
                )
                if r and isinstance(r.get("data"), dict):
                    body = r["data"].get("value")
                    if body:
                        out[f"m_{seat}_body"] = str(body)
                running = out.get(f"m_{seat}_on", self.massage[seat].get("on"))
                if running:
                    r = c.request_sync(
                        "getSeatMassageMode", "seat", {"method": "get", "position": pos},
                        timeout=0.7, match={"position": pos},
                    )
                    if r and isinstance(r.get("data"), dict) and r["data"].get("value"):
                        out[f"m_{seat}_mode"] = str(r["data"]["value"])
                    r = c.request_sync(
                        "getSeatMassageStrength", "seat", {"method": "get", "position": pos},
                        timeout=0.7, match={"position": pos},
                    )
                    if r and isinstance(r.get("data"), dict) and r["data"].get("value"):
                        out[f"m_{seat}_strength"] = str(r["data"]["value"])
            except Exception:  # noqa: BLE001
                _LOGGER.debug("按摩状态查询异常(%s)", seat, exc_info=True)
        return out

    def _apply_slow(self, out: dict) -> None:
        for seat in SEAT_POS:
            for kind in ("heat", "vent"):
                k = f"{seat}_{kind}"
                if k in out and out[k] is not None:
                    self.seats[seat][kind] = out[k]
        for side in ("front", "rear"):
            if f"{side}_pct" in out:
                try:
                    self.shade[side]["pct"] = int(out[f"{side}_pct"])
                except (TypeError, ValueError):
                    pass
            if f"{side}_status" in out:
                self.shade[side]["status"] = out[f"{side}_status"]
        song = out.get("song")
        if isinstance(song, dict):
            self._apply_song(song)
        navi = out.get("navi")
        if isinstance(navi, dict) and navi.get("naviStatus"):
            self.navi["status"] = navi["naviStatus"]
            self.navi["updated"] = time.time()
        destination = out.get("destination")
        if isinstance(destination, dict) and destination:
            self.navi["destination"] = destination
            self.navi["updated"] = time.time()
        if str(self.navi.get("status") or "").lower() in (
            "nonavi", "no_navi", "not_navigating", "idle", "0",
        ):
            self.navi["guide"] = None
            self.navi["destination"] = None
        # 按摩
        for seat in MASSAGE_POS:
            m = self.massage[seat]
            for key, field in (
                ("on", "on"), ("stone", "stone"),
                ("body", "body"), ("mode", "mode"), ("strength", "strength"),
            ):
                k = f"m_{seat}_{key}"
                if k in out and out[k] is not None:
                    m[field] = out[k]
            if out.get(f"m_{seat}_body") in ("off", "", "0"):
                # 部位 off 即按摩未运行，模式/力度无意义（查询失败时为 None，不动缓存）
                m["mode"] = None
                m["strength"] = None
        # 加速度 / 音量 / 超级节能 / 歌词
        if out.get("acc_x") is not None:
            self.accel["x"] = out["acc_x"]
            self.accel["updated"] = time.time()
        if out.get("acc_y") is not None:
            self.accel["y"] = out["acc_y"]
            self.accel["updated"] = time.time()
        if out.get("volume") is not None:
            self.volume["level"] = out["volume"]
            self.volume["updated"] = time.time()
        if out.get("vol_max") is not None:
            self.volume["max"] = out["vol_max"]
        if out.get("vol_min") is not None:
            self.volume["min"] = out["vol_min"]
        if out.get("muted") is not None:
            self.volume["muted"] = out["muted"]
        if out.get("super_eco") is not None:
            self.veh_mode["super_eco"] = out["super_eco"]
            self.veh_mode["updated"] = time.time()
        if out.get("lyric") is not None:
            self.lyric["text"] = out["lyric"]
            self.lyric["audio_id"] = out.get("lyric_audio_id")
            self.lyric["updated"] = time.time()

    # ---------- 控制（MQTT 主 / 云端备） ----------
    async def _send_mqtt(
        self,
        fn: str,
        domain: str,
        body: dict,
        timeout: float = 1.5,
        probe: dict | None = None,
    ) -> bool:
        """写指令。ret=0 成功；无应答时用一次读探测判断车机是否睡着。

        车机睡眠（Wi-Fi 掉/网关休眠）时 publish 仍可能"成功"，但不会有任何应答，
        这时必须立刻判定离线并让调用方走云端备份，而不是每条指令白等超时。
        """
        if not self.available:
            return False
        sent, ret = await self.hass.async_add_executor_job(
            lambda: self._client.set_sync(fn, domain, body, timeout=timeout)
        )
        if not sent:
            return False
        if ret is None:
            # 无应答：读一次状态探测链路
            probe_fn, probe_pos = (probe or {}).get("fn"), (probe or {}).get("pos")
            alive = True
            if probe_fn:
                r = await self.hass.async_add_executor_job(
                    lambda: self._client.ac_get(probe_fn, probe_pos, timeout=1.2)
                )
                alive = r is not None
            if not alive:
                self._degraded_until = time.time() + 120
                _LOGGER.info("IM 车机无应答（疑似休眠/离网），120 秒内控制走云端备份")
                self._notify()
                return False
            ret = 0
        ok = ret == 0
        if ok:
            self.last_via = "mqtt"
        else:
            _LOGGER.debug("IM MQTT 指令被拒(%s ret=%s)", fn, ret)
        return ok

    async def _send_cloud(self, chain: list[tuple[bool, str, str]]) -> dict | None:
        client = self.store.get("client")
        if not client:
            return None
        try:
            r = await self.hass.async_add_executor_job(
                client.control_chain, self.vin, chain
            )
            self.last_via = "cloud"
            self.store["last_control"] = {
                "command": chain[0][1],
                "value": chain[0][2],
                **r,
            }
            return r
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("云端控制失败: %s", e)
            return None

    async def async_ac_cloud_send(self, value: str) -> bool:
        """下发云端 RMT_AC，仅允许下电/整备状态使用。"""
        if not self.cloud_ac_available:
            return False
        r = await self._send_cloud([(True, "RMT_AC", value)])
        if not r:
            return False
        if r.get("pending"):
            return True
        rc = str((r.get("result") or {}).get("resultCode") or "")
        return rc in ("200", "0")

    async def async_ac_cloud_set_temperature(self, temp: float) -> bool:
        """熄火远程开机并设温（RMT_AC 2:30:{temp}）。"""
        return await self.async_ac_cloud_send(AC_ON.format(temp=int(temp)))

    async def async_ac_cloud_set_power(self, on: bool, temp: float | None = None) -> bool:
        """熄火远程空调开关；开启时同时设置目标温度。"""
        if not on:
            return await self.async_ac_cloud_send(AC_OFF)
        return await self.async_ac_cloud_send(AC_ON.format(temp=int(temp or 24)))

    async def async_ac_set_temperature(self, zone: str, temp: float, dual: bool = True) -> bool:
        """MQTT 设温；主驾区在熄火且 MQTT 断链时可回落云端。"""
        pos = AC_POS[zone]
        value = f"{temp:.1f}"
        ok = await self._send_mqtt(
            "setTemperature",
            "aircondition",
            {"method": "POST", "value": value, "position": pos},
            probe={"fn": "getTemperature", "pos": pos},
        )
        if ok:
            self.ac[zone]["temp"] = temp
            self._notify()
            return True
        if dual and zone == "left" and self.cloud_ac_available:
            ok = await self.async_ac_cloud_set_temperature(temp)
            if ok:
                self.ac[zone]["temp"] = temp
                self._notify()
        return ok

    async def async_ac_set_power(self, on: bool, temp: float | None = None) -> bool:
        ok = await self._send_mqtt(
            "setACStatus",
            "aircondition",
            {"method": "POST", "value": "on" if on else "off"},
            probe={"fn": "getACStatus"},
        )
        if not ok and self.cloud_ac_available:
            ok = await self.async_ac_cloud_set_power(on, temp)
        if ok:
            self.ac_power = on
            self._notify()
        return ok

    async def async_ac_set_auto(self, zone: str, on: bool) -> bool:
        pos = "09" if zone == "rear" else "0"
        val = "on" if on else "off"
        if zone == "rear":
            # 后排 AUTO 开关实测（2026-12-07 手机 cockpitbuddy 抓包）走 acPowerStatus，
            # 不是 setAUTOStatus（后者车端静默接受但不生效）。关→风量变 0，开→风量变 Auto。
            fn = "acPowerStatus"
        else:
            # 前排 AUTO 无实测样本，保留原 setAUTOStatus
            fn = "setAUTOStatus"
        ok = await self._send_mqtt(
            fn,
            "aircondition",
            {"method": "POST", "value": val, "position": pos},
            probe={"fn": "getAUTOStatus", "pos": pos},
        )
        if ok:
            self.ac[zone]["auto"] = on
            if zone != "rear":
                self.ac["left"]["auto"] = on
                self.ac["right"]["auto"] = on
            self._notify()
        return ok

    async def async_ac_set_fan(self, zone: str, value: str) -> bool:
        if zone == "rear":
            ok = await self._send_mqtt(
                "acVolumeRear",
                "aircondition",
                {"method": "POST", "value": value, "position": "09"},
            )
        else:
            # 前排风机共用：pos 固定 0（pos=1 车端不支持）
            ok = await self._send_mqtt(
                "setWindSize",
                "aircondition",
                {"method": "POST", "value": value, "position": "0"},
            )
        if ok:
            self.ac["left"]["fan"] = value
            if zone != "rear":
                self.ac["right"]["fan"] = value
            else:
                self.ac["rear"]["fan"] = value
            self._notify()
        return ok

    async def async_ac_set_wind(self, zone: str, value: str) -> bool:
        """风向。前排与风量一样共用一套出风口（pos=0），后排独立（pos=09）。"""
        pos = "09" if zone == "rear" else "0"
        ok = await self._send_mqtt(
            "setWindDirection",
            "aircondition",
            {"method": "POST", "value": value, "position": pos},
            timeout=3.0,  # 车机 Wi-Fi 弱时 RTT 可达 1.5s，用默认 1.5s 会误判超时
            probe={"fn": "getWindDirection", "pos": pos},
        )
        if ok:
            self.ac[zone]["wind"] = value
            if zone != "rear":
                self.ac["left"]["wind"] = value
                self.ac["right"]["wind"] = value
            self._notify()
        return ok

    async def async_seat_set(self, seat: str, kind: str, level: str, dual: bool = True) -> bool:
        """level: off/low/mid/high；MQTT 主，云端备（三排无云端）。"""
        pos = SEAT_POS[seat]
        fn = "setSeatHeat" if kind == "heat" else "setSeatVentilation"
        ok = await self._send_mqtt(
            fn,
            "seat",
            {"method": "POST", "value": level, "position": pos},
            probe={"fn": "getSeatHeat", "pos": pos},
        )
        if not ok and dual and seat in CLOUD_SEAT:
            lv = CLOUD_SEAT_LEVEL.get(level, 0)
            cmd = "1" if kind == "heat" else "2"
            chain = [(True, SEAT_HEATING_CMD if kind == "heat" else SEAT_VENT_CMD,
                      f"{lv}:{CLOUD_SEAT[seat]}")]
            r = await self._send_cloud(chain)
            ok = r is not None
        if ok:
            self.seats[seat][kind] = level
            self._notify()
        return ok

    # ---- 座椅按摩（仅 MQTT；云端无按摩指令）----
    async def _massage_send(self, seat: str, fn: str, value) -> bool:
        if not self.available or seat not in MASSAGE_POS:
            return False
        body: dict = {"method": "POST", "position": MASSAGE_POS[seat]}
        if value is not None:
            body["value"] = value
        # seatMassageSwitch 车端不回 ret 应答，_send_mqtt 会在无应答时按链路存活判成功
        ok = await self._send_mqtt(fn, "seat", body, timeout=1.8)
        if ok:
            self.last_via = "mqtt"
        return ok

    async def async_massage_switch(self, seat: str, on: bool) -> bool:
        """总开关。开启必须发数字 1（字符串 "on" 车端 ret=5 直接拒），关闭发 "0"。"""
        ok = await self._massage_send(seat, "seatMassageSwitch", 1 if on else "0")
        if ok:
            self.massage[seat]["on"] = on
            if not on:
                self.massage[seat].update({"body": "off", "mode": None, "strength": None})
            self._notify()
            await self.async_poll_massage(seat)
        return ok

    async def async_massage_body(self, seat: str, body_value: str) -> bool:
        """部位。必须先开按摩；换部位后模式随部位变化（缓存清空，回读为准）。"""
        if not (self.massage[seat].get("on") or False):
            # 未开按摩时先自动打开，避免车端 ret=1
            await self.async_massage_switch(seat, True)
        ok = await self._massage_send(seat, "setSeatMassageBody", body_value)
        if ok:
            self.massage[seat]["body"] = body_value
            self.massage[seat]["mode"] = None
            self._notify()
            await self.async_poll_massage(seat)
        return ok

    async def async_massage_mode(self, seat: str, mode_value: str) -> bool:
        ok = await self._massage_send(seat, "setSeatMassageMode", mode_value)
        if ok:
            self.massage[seat]["mode"] = mode_value
            self._notify()
            await self.async_poll_massage(seat)
        return ok

    async def async_massage_strength(self, seat: str, level: str) -> bool:
        ok = await self._massage_send(seat, "setSeatMassageStrength", level)
        if ok:
            self.massage[seat]["strength"] = level
            self._notify()
            await self.async_poll_massage(seat)
        return ok

    async def async_massage_stone(self, seat: str, on: bool) -> bool:
        ok = await self._massage_send(seat, "heatStoneMassage", "on" if on else "off")
        if ok:
            self.massage[seat]["stone"] = on
            self._notify()
            await self.async_poll_massage(seat)
        return ok

    async def async_poll_massage(self, seat: str | None = None) -> None:
        if not self.available:
            return
        data = await self.hass.async_add_executor_job(self._poll_massage, seat)
        if data:
            self._apply_slow(data)
            self._notify()

    async def async_load_massage_tables(self) -> None:
        """按座拉取部位表（内含每部位可用模式）与力度表，拉不到的座留空由实体用兜底表。"""
        if not self.available or self._tables_loading:
            return
        self._tables_loading = True
        try:
            data = await self.hass.async_add_executor_job(self._poll_massage_tables)
            if data:
                self.massage_tables.update(data)
                self._notify()
        finally:
            self._tables_loading = False

    def _poll_massage_tables(self) -> dict:
        out: dict = {}
        c = self._client
        for seat, pos in MASSAGE_POS.items():
            bodies: list = []
            try:
                r = c.request_sync(
                    "getAIOSSeatMassageBodyList", "seat", {"method": "GET", "position": pos},
                    timeout=1.2, match={"position": pos},
                )
                raw = (r or {}).get("data")
                items = raw.get("value") if isinstance(raw, dict) else raw
                if isinstance(items, list):
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        val = it.get("value")
                        if not val:
                            continue
                        modes = []
                        for m in it.get("mode") or []:
                            if isinstance(m, dict) and m.get("value"):
                                modes.append(str(m["value"]))
                            elif isinstance(m, str) and m:
                                modes.append(m)
                        bodies.append({
                            "value": str(val),
                            "name": it.get("name") or str(val),
                            "modes": modes,
                        })
            except Exception:  # noqa: BLE001
                _LOGGER.debug("按摩部位表拉取失败(%s)", seat, exc_info=True)
            entry: dict = {}
            if bodies:
                entry["bodies"] = bodies
            try:
                r = c.request_sync(
                    "getAIOSSeatMassageStrengthLevelList", "seat",
                    {"method": "GET", "position": pos}, timeout=1.0, match={"position": pos},
                )
                raw = (r or {}).get("data")
                items = raw.get("value") if isinstance(raw, dict) else raw
                strengths = [
                    {"value": str(it["value"]), "name": it.get("name") or str(it["value"])}
                    for it in (items or [])
                    if isinstance(it, dict) and it.get("value")
                ]
                if strengths:
                    entry["strengths"] = strengths
            except Exception:  # noqa: BLE001
                _LOGGER.debug("按摩力度表拉取失败(%s)", seat, exc_info=True)
            if entry:
                out[seat] = entry
        return out

    # ---- 音乐 ----
    async def async_music_control(self, action: str) -> bool:
        ok = await self._send_mqtt(
            "playControl", "music", {"method": "GET", "action": action}, timeout=1.5
        )
        if ok:
            if action == "resume":
                self.music["play_state"] = 2
            elif action == "pause":
                self.music["play_state"] = 3
            self._notify()
            r = await self.hass.async_add_executor_job(
                lambda: self._client.request_sync(
                    "currentSongChanged", "music", {"method": "GET"}, timeout=1.2
                )
            )
            if r and isinstance(r.get("data"), dict):
                ps = r["data"].get("playState")
                if ps is not None:
                    self.music["play_state"] = ps
                    self._notify()
        return ok

    async def async_music_seek(self, position_s: int) -> bool:
        ok = await self._send_mqtt(
            "positionChanged",
            "music",
            {"method": "POST", "position": int(position_s)},
            timeout=2,
        )
        if ok:
            self.music["position_ms"] = int(position_s) * 1000
            self._notify()
        return ok

    # ---- 音量 ----
    async def async_set_volume(self, level: int) -> bool:
        """设绝对音量（车端 0~39，实际区间以读到 min/max 为准）。"""
        lo = self.volume.get("min")
        hi = self.volume.get("max")
        try:
            lo = int(lo) if lo is not None else 0
            hi = int(hi) if hi is not None else 39
        except (TypeError, ValueError):
            lo, hi = 0, 39
        lv = max(lo, min(hi, int(level)))
        ok = await self._send_mqtt(
            "volumeChanged", "volume", {"method": "POST", "volume": lv}, timeout=1.5
        )
        if ok:
            self.volume["level"] = lv
            self.volume["updated"] = time.time()
            self._notify()
        return ok

    # ---- 遮阳帘 ----
    async def async_shade_action(self, side: str, action: str) -> bool:
        fn = "sunroofRearShade" if side == "rear" else "sunroofShade"
        ok = await self._send_mqtt(fn, "carbody", {"method": "POST", "value": action})
        if ok:
            self.shade[side]["status"] = action
            self._notify()
        return ok

    async def async_shade_pct(self, side: str) -> int | None:
        fn = "sunroofRearPercentage" if side == "rear" else "sunroofPercentage"
        r = await self.hass.async_add_executor_job(
            lambda: self._client.request_sync(fn, "carbody", {"method": "GET"}, timeout=1.0)
        )
        if r and isinstance(r.get("data"), dict):
            try:
                pct = int(r["data"].get("value"))
                self.shade[side]["pct"] = pct
                return pct
            except (TypeError, ValueError):
                return None
        return None

    async def async_shade_set_position(self, side: str, target: int) -> bool:
        """闭环定位：开/关 + 高频查开度，到阈值发 Stop（过冲补偿 前排+4/后排+1）。"""
        target = max(0, min(100, target))
        cur = await self.async_shade_pct(side)
        if cur is None:
            return False
        overshoot = 4 if side == "front" else 1
        if target == cur:
            return True
        action = "AutoOpening" if target > cur else "AutoCloseing"
        if not await self.async_shade_action(side, action):
            return False
        stop_at = target - overshoot if action == "AutoOpening" else target + overshoot
        for _ in range(120):  # 最多 ~36s
            await asyncio.sleep(0.3)
            pct = await self.async_shade_pct(side)
            if pct is None:
                continue
            if action == "AutoOpening" and pct >= max(stop_at, 1):
                break
            if action == "AutoCloseing" and pct <= max(stop_at, 0):
                break
        await self.async_shade_action(side, "Stop")
        await asyncio.sleep(0.6)
        await self.async_shade_pct(side)
        self._notify()
        return True
