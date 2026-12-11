"""多车 MQTT 路由：给每辆车的 ImLink 动态分配车机 IP。

实测约束（2026-12-09）：车机 broker 接入名额极紧，随机 MAC 注册返回
ret=2「已达接入数量限制」且拿不到请求应答；只有 entry_id 派生的稳定 MAC
才能注册成功并拿到 getVehicleInfo。因此本协调器不另开探测连接，而是复用
每辆车自己的 ImLink（稳定 MAC）：让该链路连到候选 IP，注册成功后用
request_sync 发 getVehicleInfo 校验这个 IP 上的车 VIN 是否属于本车。

并发约定（重要）：本协调器是链路生命周期（start/stop/set_host）的**唯一所有者**。
ImLink 把 managed_by_router=True 后，它的轮询循环只查询数据和发心跳，
绝不碰连接；所有重建/切换都走本类，并持有 _lock。此前两边并发调用造成
同一 client_id 在几秒内连两次、注册两次，被 broker 互踢，实体全灰。

规则（车主确认）：
- 候选 IP = 用户手填 + 内置兜底（immotors.lan / 192.168.100.1）。
- 每 PROBE_INTERVAL 秒重新分配一轮；链路不健康时每 UNHEALTHY_RECONNECT 秒重建。
- 每个 IP 上读到 VIN 后，只分配给车库里 VIN 匹配的那辆车；陌生 VIN 忽略。
- 同一 VIN 被多个 IP 命中：保留延迟最低的 IP，其余进 COOLDOWN 秒冷却。
- 同一个 IP 换车（这轮 vin1、下轮 vin2）→ 路由随之更新，实现动态路由。
- 无可用 IP 的车：链路断开，实体回落云端。
- 探测拿不到 VIN 的 IP：本轮不用、不进冷却，下轮重试，不影响已正常链路。
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

BUILTIN_HOSTS = ("immotors.lan", "192.168.100.1")
PROBE_INTERVAL = 300
COOLDOWN_SECONDS = 300
HEALTH_INTERVAL = 20       # 链路健康检查周期
UNHEALTHY_RECONNECT = 60   # 已分配地址但始终连不上时，多久重建一次


def _resolve(host: str) -> str | None:
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None


class MqttRoutingManager:
    """周期性为每个 ImLink 分配匹配其 VIN 的车机 IP，并独占管理连接生命周期。"""

    def __init__(
        self,
        hass,
        hosts: list[str],
        links: dict[str, Any],
        interval: int = PROBE_INTERVAL,
        cooldown: int = COOLDOWN_SECONDS,
    ) -> None:
        """links: {vin: ImLink}。协调器通过 link 的 async_* 生命周期方法操纵链路。"""
        self.hass = hass
        self.hosts = list(dict.fromkeys(h for h in hosts if h))
        self.links = links
        self.interval = interval
        self.cooldown = cooldown
        self._cooldown_until: dict[str, float] = {}
        self.route: dict[str, str | None] = {}
        self._task: asyncio.Task | None = None
        self._stopped = False
        # 所有探测、分配、重建共用的锁：杜绝并发 stop/start 造成重复建连
        self._lock = asyncio.Lock()
        self._unhealthy_since: dict[str, float] = {}
        self._last_probe = 0.0

    async def async_start(self) -> None:
        if self._task:
            return
        self._stopped = False
        for link in self.links.values():
            link.managed_by_router = True
        await self.async_probe_once()
        self._task = self.hass.async_create_task(self._loop())

    async def async_stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            self._task = None

    async def async_set_hosts(self, hosts: list[str]) -> None:
        self.hosts = list(dict.fromkeys(h for h in hosts if h))
        await self.async_probe_once()

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                await asyncio.sleep(HEALTH_INTERVAL)
                if self._stopped:
                    break
                await self._heal()
                now = time.monotonic()
                if now - self._last_probe >= self.interval:
                    await self.async_probe_once()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                _LOGGER.warning("MQTT 路由任务异常", exc_info=True)

    async def _same_host(self, link: Any, host: str | None) -> bool:
        """按解析后的 IP 比较，避免 immotors.lan 与它的 IP 被当成两个地址。"""
        if not host:
            return False
        cur, want = await asyncio.gather(
            self.hass.async_add_executor_job(_resolve, link._client.host),
            self.hass.async_add_executor_job(_resolve, host),
        )
        return bool(cur and want and cur == want)

    async def _heal(self) -> None:
        """已分配地址却连不上的链路，在锁内做受控重建。"""
        async with self._lock:
            now = time.monotonic()
            for vin, link in self.links.items():
                want = self.route.get(vin)
                if want and not link._client.linked:
                    since = self._unhealthy_since.setdefault(vin, now)
                    if now - since < UNHEALTHY_RECONNECT:
                        continue
                    # 车机不可达时不重建，省得每轮制造一串 TIME_WAIT
                    if not await self.hass.async_add_executor_job(_resolve, want):
                        self._unhealthy_since[vin] = now
                        continue
                    _LOGGER.info(
                        "MQTT 路由：%s 链路不健康超过 %ds，重建 %s",
                        vin[-6:], UNHEALTHY_RECONNECT, want,
                    )
                    await link.async_reconnect()
                    self._unhealthy_since[vin] = now
                else:
                    self._unhealthy_since.pop(vin, None)

    async def _probe_ip_for_vin(
        self, link: Any, host: str, ip: str, timeout: float = 4.0
    ) -> tuple[str | None, float]:
        """让给定 link 连到 host，读 getVehicleInfo 的 VIN 与延迟。

        返回 (vin, latency_ms)。vin=None 表示连上但没拿到应答。
        注意：复用该 link 的 client（稳定 MAC），不新建连接；只有解析 IP 不同
        才切地址，避免 mDNS 名和 IP 之间来回切换打断注册。
        """
        t0 = time.monotonic()

        def _do():
            client = link._client
            if _resolve(client.host) != ip:
                client.set_host(host)
            if not client._started:
                client.start()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not client._registered:
                time.sleep(0.05)
            if not client._registered:
                return None, round((time.monotonic() - t0) * 1000, 1)
            resp = client.request_sync(
                "getVehicleInfo", "vehicleinfo", {"method": "get", "position": ""},
                timeout=2.0,
            )
            if not resp or resp.get("ret") != 0:
                return None, round((time.monotonic() - t0) * 1000, 1)
            data = resp.get("data") or {}
            return str(data.get("vin") or "").upper() or None, round(
                (time.monotonic() - t0) * 1000, 1
            )

        return await self.hass.async_add_executor_job(_do)

    async def async_probe_once(self) -> dict[str, str | None]:
        """跑一轮：为每个候选 IP 找 VIN，再分配给对应车。"""
        async with self._lock:
            return await self._probe_once_locked()

    async def _probe_once_locked(self) -> dict[str, str | None]:
        self._last_probe = time.monotonic()
        now = self._last_probe
        for h in list(self._cooldown_until):
            if self._cooldown_until[h] <= now:
                del self._cooldown_until[h]

        # 链路已健康时跳过探测：探测需要把链路切到候选 IP，会打断注册并
        # 让 available 短暂变 False；稳态下每 5 分钟一次会造成周期性变灰。
        if self.route and any(self.route.values()):
            healthy = True
            for vin, link in self.links.items():
                want = self.route.get(vin)
                if want and not (
                    link._client.linked and await self._same_host(link, want)
                ):
                    healthy = False
                    break
            if healthy:
                return self.route

        candidates = [h for h in self.hosts if h not in self._cooldown_until]
        resolved = await asyncio.gather(
            *(self.hass.async_add_executor_job(_resolve, h) for h in candidates)
        )
        pairs = [(h, ip) for h, ip in zip(candidates, resolved) if ip]
        # 按解析后的 IP 去重：mDNS 名和它对应的 IP 是同一台车机，不能当作两个候选
        seen_ip: set[str] = set()
        deduped: list[tuple[str, str]] = []
        for h, ip in pairs:
            if ip in seen_ip:
                continue
            seen_ip.add(ip)
            deduped.append((h, ip))
        pairs = deduped

        # 用第一辆车的 link 依次探测每个 IP 的 VIN（同一时刻一条连接，不超额）。
        probe_link = next(iter(self.links.values()), None)
        if probe_link is None:
            return self.route

        ip_vin: dict[str, tuple[str, float]] = {}  # host -> (vin, latency)
        for host, ip in pairs:
            vin, latency = await self._probe_ip_for_vin(probe_link, host, ip)
            if vin:
                ip_vin[host] = (vin, latency)
                if vin in self.links:
                    _LOGGER.debug("MQTT 路由：%s → %s（%.0fms）", host, vin[-6:], latency)
                else:
                    _LOGGER.debug("MQTT 路由：%s → 陌生 VIN %s，忽略", host, vin[-6:])
            else:
                _LOGGER.debug("MQTT 路由：%s 无 VIN 应答（%.0fms）", host, latency)
            # 每找到一个已知车辆就少切一次地址：车机 broker 对同一 client_id
            # 的连续 stop/start 很敏感，切得越少越不容易触发互踢。
            if all(v in {v2 for v2, _ in ip_vin.values()} for v in self.links):
                break
        # 探测结束不盲目 stop：下面按分配结果统一处理，能复用已注册链路就复用，
        # 少一次 stop/start 就少一次重复建连的机会。

        by_vin: dict[str, list[tuple[str, float]]] = {}
        for host, (vin, latency) in ip_vin.items():
            if vin in self.links:
                by_vin.setdefault(vin, []).append((host, latency))

        new_route: dict[str, str | None] = {vin: None for vin in self.links}
        for vin, opts in by_vin.items():
            opts.sort(key=lambda x: x[1])  # 延迟低优先
            new_route[vin] = opts[0][0]
            for host, _lat in opts[1:]:
                self._cooldown_until[host] = now + self.cooldown
                _LOGGER.info(
                    "MQTT 路由：%s 与 %s 同为 %s，冷却较慢的 %s %ds",
                    opts[0][0], host, vin[-6:], host, self.cooldown,
                )

        changed = new_route != self.route
        self.route = new_route
        _LOGGER.info(
            "MQTT 路由分配：%s",
            ", ".join(f"{v[-6:]}→{h}" for v, h in new_route.items() if h) or "无可用车机",
        )

        for vin, link in self.links.items():
            want = new_route.get(vin)
            client = link._client
            if not want:
                if client._started:
                    await self.hass.async_add_executor_job(client.stop)
                self._unhealthy_since.pop(vin, None)
                continue
            if await self._same_host(link, want):
                if not client._started:
                    await link.async_switch_host(want)
                else:
                    self._unhealthy_since.pop(vin, None)
            else:
                await link.async_switch_host(want)
                self._unhealthy_since.pop(vin, None)
        if changed:
            _LOGGER.debug("MQTT 路由本轮发生变化")
        return new_route
