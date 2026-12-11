"""IM Link 局域网 MQTT 直连通道（车机 8883，AES-256-CBC）。

设计要点：
- paho-mqtt 跑在独立线程（HA 自带 paho 2.x），所有网络等待不阻塞事件循环；
- 请求在 executor 里同步等待应答（轮询 deque，与逆向脚本同模型，稳定）；
- 推送（msg_type=3）通过 hass.loop.call_soon_threadsafe 派发到事件循环；
- 断线自动重连，重连后自动重新订阅 + 重新注册（msg_type=0）；
- 遗嘱帧 msg_type=5，车机可感知异常掉线。
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

import paho.mqtt.client as mqtt
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

# 逆向自 cockpitbuddy（AES-256-CBC，key/iv 均硬编码）
_AES_KEY = base64.b64decode("Wm5+W9cH53AiyLzh09Ji5s9xkdCLiBY0eLkzAe36Jds=")
_AES_IV = b"LiBY0eLkzAe36Jds"

DEFAULT_PORT = 8883
REGISTER_TOPIC = "/peripheral/phone"
SUBSCRIBE_TOPIC = "/peripheral/phone/#"

# 注册时声明支持的域（车机据此推送）
DOMAINS = [
    "nearControl",
    "aircondition",
    "seat",
    "music",
    "carbody",
    "navigation",
    "vehicleinfo",
]

# msg_type
MT_REGISTER = 0
MT_REPLY_REGISTER = 1
MT_REQUEST = 2
MT_PUSH = 3
MT_FETCH_REPLY = 4
MT_WILL = 5


def _pkcs7_pad(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def aes_encrypt(plain: bytes) -> bytes:
    enc = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).encryptor()
    return enc.update(_pkcs7_pad(plain)) + enc.finalize()


def aes_decrypt(cipher: bytes) -> bytes | None:
    if not cipher or len(cipher) % 16:
        return None
    dec = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).decryptor()
    raw = dec.update(cipher) + dec.finalize()
    pad = raw[-1]
    if 1 <= pad <= 16 and raw[-pad:] == bytes([pad]) * pad:
        raw = raw[:-pad]
    return raw


def build_payload(msg_type: int, data: Any) -> bytes:
    body = {
        "msg_type": msg_type,
        "msg_id": str(uuid.uuid4()).upper(),
        "timestamp": int(time.time() * 1000),
        "data": data,
    }
    return aes_encrypt(json.dumps(body, separators=(",", ":")).encode())


class ImMqttClient:
    """一条到车机的长连接。host 可为车机热点网关（192.168.100.1）或局域网 IP。"""

    def __init__(self, hass, host: str, vin: str, port: int = DEFAULT_PORT, mac: str | None = None):
        self.hass = hass
        self.host = host
        self.port = port
        self.vin = vin
        # MAC 必须由上层用配置实例的稳定标识派生并注入：车机 broker 有接入数
        # 上限，每次重启换 MAC 会累积占名额，最终导致手机/HA 都连不上(ret=2
        # "已达接入数量限制")。仅独立使用时才退化为随机。
        self.mac = mac or str(uuid.uuid4())
        # 生命周期锁：start/stop/set_host 必须由单一所有者串行调用。
        # 多车路由与轮询循环曾并发调用，导致同一 client_id 连两次互踢。
        self._life_lock = threading.RLock()
        self._lock = threading.Lock()
        self._replies: deque[dict] = deque(maxlen=200)
        self._listeners: dict[str, list[Callable[[dict], None]]] = {}
        self._state_listeners: list[Callable[[bool], None]] = []
        self._connected = False
        self._registered = False
        self._registered_ts = 0.0
        self._last_msg_ts = 0.0
        self._client: mqtt.Client | None = None
        self._started = False

    # ---------- 生命周期 ----------
    def set_host(self, host: str) -> bool:
        """切换车机地址（车在热点/家里之间移动时 IP 会变）。"""
        if not host or host == self.host:
            return False
        with self._life_lock:
            _LOGGER.info("IM MQTT 切换车机地址：%s → %s", self.host, host)
            was_started = self._started
            self.stop()
            self.host = host
            if was_started:
                self.start()
        return True

    def start(self) -> None:
        with self._life_lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._started:
            return
        self._started = True
        c = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"zhiji-ha-{self.mac[:8]}",
            protocol=mqtt.MQTTv5,
        )
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.reconnect_delay_set(min_delay=2, max_delay=60)
        # 遗嘱：异常掉线时车机收到 msg_type=5
        c.will_set(
            REGISTER_TOPIC, build_payload(MT_WILL, {"mac": self.mac}), qos=0, retain=False
        )
        self._client = c
        try:
            c.connect_async(self.host, self.port, keepalive=60)
            c.loop_start()
            _LOGGER.info("IM MQTT 通道启动：%s:%s", self.host, self.port)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("IM MQTT 启动失败(%s:%s): %s", self.host, self.port, e)

    def stop(self) -> None:
        with self._life_lock:
            self._started = False
            c = self._client
            if c:
                try:
                    # 先摘掉回调：paho 网络线程里可能还有在途 CONNACK/报文，
                    # 若不摘除，旧连接会在新连接之后回调，把状态和注册次序搅乱。
                    c.on_connect = None
                    c.on_disconnect = None
                    c.on_message = None
                    # 主动发 will(msg_type=5) 通知车机下线，让 broker 立即释放接入名额；
                    # 否则只有异常掉线时 broker 才会代发遗嘱，正常重启会残留名额累积占满。
                    if self._registered:
                        c.publish(REGISTER_TOPIC, build_payload(MT_WILL, {"mac": self.mac}), qos=0)
                    c.disconnect()
                    c.loop_stop()
                except Exception:  # noqa: BLE001
                    pass
            self._client = None
            self._registered = False
            self._set_connected(False)

    # ---------- paho 回调（网络线程） ----------
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", False):
            _LOGGER.warning("IM MQTT 连接被拒: %s", reason_code)
            return
        _LOGGER.info("IM MQTT 已连接 %s:%s", self.host, self.port)
        self._set_connected(True)
        client.subscribe(SUBSCRIBE_TOPIC, qos=0)
        self._register()

    def _register(self) -> None:
        if not self._client:
            return
        payload = build_payload(
            MT_REGISTER,
            {
                "mac": self.mac,
                "name": "Android",
                "version": "v2.1.0",
                "domains": DOMAINS,
            },
        )
        self._client.publish(REGISTER_TOPIC, payload, qos=0)
        _LOGGER.info("IM MQTT 已发送注册（mac=%s）", self.mac)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        _LOGGER.info("IM MQTT 断开（%s），将自动重连", reason_code)
        self._set_connected(False)

    def _on_message(self, client, userdata, msg):
        raw = aes_decrypt(msg.payload)
        if not raw:
            return
        try:
            j = json.loads(raw.decode())
        except Exception:  # noqa: BLE001
            return
        mt = j.get("msg_type")
        data = j.get("data")
        self._last_msg_ts = time.time()
        if mt == MT_REPLY_REGISTER:
            self._registered = True
            self._registered_ts = time.time()
            _LOGGER.info("IM MQTT 注册成功：%s", data)
            return
        if not isinstance(data, dict):
            return
        fn = data.get("function")
        if not fn:
            return
        if mt == MT_FETCH_REPLY or mt == MT_PUSH:
            with self._lock:
                self._replies.append(
                    {
                        "function": fn,
                        "msg_type": mt,
                        "ret": data.get("ret"),
                        "payload": data.get("data"),
                        "ts": time.time(),
                    }
                )
            if mt == MT_PUSH:
                self._dispatch(fn, data.get("data"))

    def _dispatch(self, fn: str, payload: Any) -> None:
        for cb in list(self._listeners.get(fn, [])):
            try:
                if self.hass:
                    self.hass.loop.call_soon_threadsafe(cb, payload)
                else:
                    cb(payload)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("IM MQTT 推送回调异常(%s)", fn, exc_info=True)

    def _set_connected(self, ok: bool) -> None:
        if self._connected == ok:
            return
        self._connected = ok
        if not ok:
            self._registered = False
        for cb in list(self._state_listeners):
            try:
                if self.hass:
                    self.hass.loop.call_soon_threadsafe(cb, ok)
                else:
                    cb(ok)
            except Exception:  # noqa: BLE001
                pass

    # ---------- 对外 API ----------
    @property
    def linked(self) -> bool:
        """仅看 TCP 连接 + 注册状态，不看报文新鲜度。用于假离线时判断链路是否还活着。"""
        return self._connected and self._registered

    @property
    def available(self) -> bool:
        """连接且已注册，且最近 5 分钟内有过报文（防止车机静默但 TCP 未断的假在线）。"""
        if not self.linked:
            return False
        latest = max(self._registered_ts, self._last_msg_ts)
        return (time.time() - latest) < 120

    def keepalive(self, timeout: float = 2.0) -> bool:
        """发一个轻量查询刷新 _last_msg_ts。

        车机熄火/睡眠时无推送也无轮询应答，120s 后 available 变 False，
        而轮询循环只在 available 时跑——会形成「越离线越不发报文」死锁。
        由上层在假离线（TCP 仍连着）时定期调用本方法打破死锁。
        返回是否收到应答（含 ret!=0 也算，只要车机回话）。
        """
        if not self.linked:
            return False
        resp = self.request_sync(
            "getVehicleInfo", "vehicleinfo", {"method": "get", "position": ""},
            timeout=timeout,
        )
        # _on_message 对任何可解密报文都会刷新 _last_msg_ts；有应答即视为链路活跃
        return resp is not None

    def add_listener(self, function: str, cb: Callable[[Any], None]) -> None:
        self._listeners.setdefault(function, []).append(cb)

    def add_state_listener(self, cb: Callable[[bool], None]) -> None:
        self._state_listeners.append(cb)

    def publish(
        self, function: str, domain: str, body: dict | None, method: str | None = None
    ) -> bool:
        """发一条请求（msg_type=2）。返回是否已发出。"""
        if not self._client or not self._connected:
            return False
        b = dict(body or {})
        if method:
            b.setdefault("method", method)
        payload = build_payload(
            MT_REQUEST, {"function": function, "domain": domain, "body": b or None}
        )
        topic = f"/peripheral/phone/{domain}/d2v/{self.mac}"
        try:
            info = self._client.publish(topic, payload, qos=0)
            return info.rc == 0
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("IM MQTT 发送失败(%s): %s", function, e)
            return False

    def request_sync(
        self,
        function: str,
        domain: str,
        body: dict | None = None,
        method: str | None = None,
        timeout: float = 3.0,
        accept_push: bool = False,
        match: dict | None = None,
    ) -> dict | None:
        """发请求并同步等应答（需在 executor 中调用）。

        返回 {"ret":..., "data":...}；超时返回 None。
        """
        t0 = time.time()
        if not self.publish(function, domain, body, method):
            return None
        deadline = t0 + timeout
        while time.time() < deadline:
            with self._lock:
                for item in reversed(self._replies):
                    if item["ts"] < t0 - 0.05:
                        break
                    if item["function"] != function:
                        continue
                    payload = item["payload"]
                    if match and isinstance(payload, dict):
                        if any(k in payload for k in match) and any(
                            str(payload.get(k)) != str(v) for k, v in match.items()
                        ):
                            continue
                    if item["msg_type"] == MT_FETCH_REPLY:
                        return {"ret": item["ret"], "data": payload}
                    if accept_push and item["msg_type"] == MT_PUSH:
                        return {"ret": 0, "data": payload}
            time.sleep(0.1)
        return None

    def set_sync(
        self,
        function: str,
        domain: str,
        body: dict,
        timeout: float = 1.2,
        match: dict | None = None,
    ) -> tuple[bool, int | None]:
        """发写指令，返回 (是否发出, 应答 ret)。ret=None 表示无应答（车机可能在睡）。"""
        t0 = time.time()
        if not self.publish(function, domain, body):
            return False, None
        deadline = t0 + timeout
        while time.time() < deadline:
            with self._lock:
                for item in reversed(self._replies):
                    if item["ts"] < t0 - 0.05:
                        break
                    if item["function"] != function:
                        continue
                    if item["msg_type"] != MT_FETCH_REPLY:
                        continue
                    payload = item["payload"]
                    if match and isinstance(payload, dict):
                        if any(k in payload for k in match) and any(
                            str(payload.get(k)) != str(v) for k, v in match.items()
                        ):
                            continue
                    return True, item["ret"]
            time.sleep(0.08)
        return True, None

    # 常用域快捷方法
    def ac_get(
        self,
        function: str,
        position: str | None = None,
        timeout: float = 3.0,
        method: str = "get",
    ):
        body: dict = {"method": method}
        match = None
        if position is not None:
            body["position"] = position
            match = {"position": position}
        return self.request_sync(
            function, "aircondition", body, timeout=timeout, match=match
        )

    def ac_set(self, function: str, value: str | None = None, position: str | None = None):
        body: dict = {"method": "POST"}
        if value is not None:
            body["value"] = value
        if position is not None:
            body["position"] = position
        return self.request_sync(function, "aircondition", body, timeout=2.5)
