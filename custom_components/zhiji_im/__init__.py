"""智己汽车 HA 集成入口."""
from __future__ import annotations

import logging
import os
import time as pytime  # 别名避免被 time.py 平台子模块覆盖（子模块 import 会 setattr 到包对象上）
import uuid
from datetime import datetime, timedelta, timezone

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import tmp_devices
from .api import IMCloudClient, IMCloudError
from .http import ZhijiCaptchaView
from .proxy import cleanup_removed_proxies, normalize_esphome_entities
from .const import BMS_PUSH_ACTIVE_STATES, DEFAULT_SCAN_INTERVAL, DOMAIN, OTA_STATUS_PROCESSING
from .mqtt_link import ImLink
from .push import ZhijiPushClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.CLIMATE,
    Platform.LOCK,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.TIME,
    Platform.DEVICE_TRACKER,
    Platform.COVER,
    Platform.LIGHT,
    Platform.SELECT,
    Platform.MEDIA_PLAYER,
]


async def _build_vehicle_store(
    hass: HomeAssistant,
    entry: ConfigEntry,
    vin: str,
    token: str,
    *,
    primary: bool = False,
) -> dict:
    """为一辆车建独立 client + coordinator + store。

    多车架构：一个 config entry（账号）下挂 N 辆车，每车一套 client/coordinator，
    实体 unique_id 与 device identifier 已按 VIN 隔离，天然不冲突。
    primary=True 时复用 entry 的 token 续期/reload 语义（当前实现由主流程负责）。
    """
    client = IMCloudClient(
        token=token,
        account_id=entry.data.get("account_id"),
        vin=vin,
        device_id=entry.data.get("device_id"),
    )
    interval = entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL)

    async def _async_update() -> dict:
        try:
            data = await hass.async_add_executor_job(client.get_status, vin)
        except IMCloudError as e:
            if e.is_auth:
                raise ConfigEntryAuthFailed(f"{vin} token 失效") from e
            raise UpdateFailed(str(e)) from e
        except Exception as e:
            raise UpdateFailed(str(e)) from e
        if not (data.get("category") or {}):
            raise UpdateFailed(f"{vin} 车况为空")
        # watch 兜底 + 里程（失败不影响主数据）
        for fn, attr in ((client.watch_fallback, None), (client.get_mileage, "mileage"),
                         (client.get_journey_overview, "journey"), (client.get_home_info, "home_info")):
            try:
                extra = await hass.async_add_executor_job(fn, vin) if attr else await hass.async_add_executor_job(fn, vin)
                if attr and extra:
                    data[attr] = extra
                elif attr is None and extra:
                    shadow = extra
                    cat = data.setdefault("category", {})
                    for blk, sub in shadow.items():
                        if blk.startswith("_"):
                            continue
                        tgt = cat.get(blk)
                        if not isinstance(tgt, dict):
                            tgt = cat.setdefault(blk, {})
                        for k, v in (sub.items() if isinstance(sub, dict) else []):
                            if v is not None and tgt.get(k) is None:
                                tgt[k] = v
            except Exception:
                pass
        return data

    try:
        coordinator = DataUpdateCoordinator(
            hass, _LOGGER, config_entry=entry,
            name=f"{DOMAIN}_{vin[-6:]}", update_method=_async_update,
            update_interval=timedelta(seconds=interval),
        )
    except TypeError:
        coordinator = DataUpdateCoordinator(
            hass, _LOGGER, name=f"{DOMAIN}_{vin[-6:]}", update_method=_async_update,
            update_interval=timedelta(seconds=interval),
        )
    await coordinator.async_config_entry_first_refresh()
    return {
        "client": client,
        "coordinator": coordinator,
        "vin": vin,
        "hass": hass,
        "entry": entry,
        "token": token,
        "esphome_entities": normalize_esphome_entities(entry.data.get("esphome_entities")),
        "last_control": {},
    }


class ZhijiTripDetailView(HomeAssistantView):
    """供 Web 控车页查询单段行程详情（iOS 签名端点）。

    HA 原生 REST 只能读实体状态，无法透传任意参数；这里注册一个带 Bearer 鉴权的
    JSON 视图，把 tripId/起止毫秒转给 IM 云并回传解密后的 poiList。
    """

    url = "/api/zhiji_im/trip_detail"
    name = "api:zhiji_im:trip_detail"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        self.hass = hass

    async def get(self, request):
        trip_id = request.query.get("tripId")
        try:
            start_ms = int(request.query.get("startMs") or 0)
            end_ms = int(request.query.get("endMs") or 0)
        except (TypeError, ValueError):
            return self.json({"success": False, "message": "非法时间戳"})
        if not trip_id or not start_ms or not end_ms:
            return self.json({"success": False, "message": "缺少 tripId/startMs/endMs"})
        stores = [
            s
            for s in self.hass.data.get(DOMAIN, {}).values()
            if isinstance(s, dict) and s.get("client")
        ]
        if not stores:
            return self.json({"success": False, "message": "智己集成未加载"})
        store = stores[0]
        vin = request.query.get("vin") or store.get("vin")
        try:
            detail = await self.hass.async_add_executor_job(
                store["client"].get_trip_detail, vin, trip_id, start_ms, end_ms
            )
        except Exception as e:
            _LOGGER.debug("行程详情查询失败(%s): %s", trip_id, e)
            return self.json({"success": False, "message": str(e)})
        return self.json({"success": True, "tripId": trip_id, "data": detail})


# 高级指令服务（绕过封装直接发指令）
SERVICE_SEND_COMMAND = "send_command"
SEND_COMMAND_SCHEMA = vol.Schema(
    {
        vol.Required("command_type"): cv.string,
        vol.Required("value"): cv.string,
        # 多车条目下必须指定目标车（VIN）；device 为可选的设备标识别名
        vol.Required("vin"): cv.string,
        vol.Optional("device"): cv.string,
        vol.Optional("use_control3", default=True): cv.boolean,
        vol.Optional("operate_device", default="watch"): cv.string,
        vol.Optional("wake_first", default=True): cv.boolean,
    }
)


def _remove_legacy_www_images(config_dir: str) -> None:
    """删除旧版写到 /config/www 的二维码/验证码 PNG（免登录 /local 暴露凭据）。"""
    www_dir = os.path.join(config_dir, "www")
    for name in ("zhiji_bind_qr.png", "zhiji_captcha.png"):
        try:
            os.remove(os.path.join(www_dir, name))
        except (FileNotFoundError, OSError):
            pass


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the zhiji_im domain once: register view + admin-only service."""
    # 清理旧版遗留的免登录图片（含 deviceId 凭据）
    await hass.async_add_executor_job(_remove_legacy_www_images, hass.config.config_dir)
    # 验证码图片鉴权 view（验证码只存内存，经签名 URL 访问）
    hass.http.register_view(ZhijiCaptchaView)

    async def handle_send_command(call):
        vin = call.data["vin"].strip().upper()
        # 在所有已加载条目中按 VIN 找目标车（多车条目 + 多条目都支持）
        target = None
        for entry_store in list(hass.data.get(DOMAIN, {}).values()):
            if not isinstance(entry_store, dict):
                continue
            if entry_store.get("vin", "").upper() == vin:
                target = entry_store
                break
            for vstore in (entry_store.get("vehicles") or {}).values():
                if (vstore.get("vin") or "").upper() == vin:
                    target = vstore
                    break
            if target:
                break
        if target is None:
            raise HomeAssistantError(f"找不到 VIN 为 {vin} 的车辆（或该集成尚未加载）")
        client = target["client"]
        data = await hass.async_add_executor_job(
            lambda: client.control(
                vin,
                call.data["command_type"],
                call.data["value"],
                use_control3=call.data["use_control3"],
                wake_first=call.data["wake_first"],
                operate_device=call.data["operate_device"],
            )
        )
        target["last_control"] = {
            "command": call.data["command_type"],
            "value": call.data["value"],
            **data,
        }
        coordinator = target.get("coordinator")
        if coordinator:
            await coordinator.async_request_refresh()

    # 任意用户都能转发任意指令到车太危险：限定管理员，且只注册一次（不随条目卸载）。
    async_register_admin_service(
        hass, DOMAIN, SERVICE_SEND_COMMAND, handle_send_command, SEND_COMMAND_SCHEMA
    )
    return True


def _cleanup_orphan_tmp_devices(hass: HomeAssistant, token: str) -> None:
    """按本地登记簿解绑遗留的临时设备（HA-TmpBind），在 executor 里跑。

    云端没有"列出已绑定设备"的接口，只能依据登记簿逐条解绑。返回 22081
    （未绑定 / 不属于本账号）说明已无需处理，一并销账，避免每次启动都重试
    同一条死记录。token 无效（22061）时全部失败、登记簿保留，等重绑后的
    新 token 或下一次启动再清。
    """
    ids = tmp_devices.load(hass.config.config_dir)
    if not ids:
        return
    done: list[str] = []
    for did in ids:
        try:
            IMCloudClient(token=token, device_id=did).unbind_device(did)
            done.append(did)
            _LOGGER.info("启动清理：遗留临时设备 HA-TmpBind(%s) 已解绑", did)
        except IMCloudError as e:
            if e.code == "22081":
                done.append(did)
            else:
                _LOGGER.debug("启动清理：临时设备 %s 解绑失败: %s", did, e)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("启动清理：临时设备 %s 解绑异常", did, exc_info=True)
    if done:
        tmp_devices.discard(hass.config.config_dir, done)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    # 上次重绑若在「删临时设备」之前崩掉，这里按登记簿补刀（失败无副作用）
    await hass.async_add_executor_job(
        _cleanup_orphan_tmp_devices, hass, entry.data["token"]
    )
    client = IMCloudClient(
        token=entry.data["token"],
        account_id=entry.data.get("account_id"),
        vin=entry.data["vin"],
        device_id=entry.data.get("device_id"),
    )
    vin = entry.data["vin"]

    # 原石托底缓存：data 每轮由 get_status 重建，原石是 30min 节流，
    # 绝大多数刷新轮次不带 stone 键 → 传感器会变 unknown。这里缓存上次
    # 成功值，每轮回填；并记录墙钟时间供实体标注数据新鲜度。
    stone_cache: dict = {}
    stone_cache_ts = None

    # 车况快照托底：gateway 偶发失败/车况为空时，沿用上次成功数据，
    # 让实体保持 available（车没真离线时数据不中断），并标注数据陈旧。
    # 真正离线由云端 isOnLine 字段如实反映，不由这里伪造。
    last_good_data: dict = {}
    last_good_at = None           # 上次成功拿到车况的墙钟时间（datetime, aware）
    stale_since = None            # 本次连续失败起始时间
    stale_failures = 0            # 连续失败轮次
    STALE_HARD_LIMIT = 6 * 3600   # 兜底最长 6h，超时才真正 UpdateFailed（防无限陈旧）

    IDLE_POLL_SECONDS = 300  # 熄火且未充电时的慢速轮询间隔

    def channel_active(data: dict) -> bool:
        """车况活跃（走实时推送）：充电中/枪连接/车辆启动/远程上电/行驶中。"""
        cat = (data or {}).get("category") or {}
        hb = cat.get("hvBattery") or {}
        pt = cat.get("powerTrain") or {}
        basic = cat.get("basic") or {}
        per = cat.get("period") or {}
        try:
            charge_status = int(hb.get("bmsChargeStatus"))
        except (TypeError, ValueError):
            charge_status = None
        # 充电中或任一充电枪连接时保持 WebSocket；快充停止但仍插枪（8）
        # 也继续盯住，便于及时捕获拔枪，而不是等 300s 慢速轮询。
        charging = charge_status in BMS_PUSH_ACTIVE_STATES or bool(
            hb.get("bmsFastPlugOn") or hb.get("bmsSlowPlugOn")
        )
        running = basic.get("usgMd") == 3 or pt.get("remoteVehStartStatus") == 1
        moving = False
        try:
            moving = float(per.get("vehSpeed") or 0) > 1
        except (TypeError, ValueError):
            pass
        return bool(charging or running or moving)

    async def _async_try_renew_token() -> bool:
        """token 失效(22061)时用固定的 deviceId 走 authentication 自动续期。

        发布安全：deviceId 是每个配置实例随机生成、绑定后固定的，账号间互不干扰。
        不用 refreshToken（那是官方 App 短信登录会话，与手表通道无关），也不用扫码。
        deviceId 尚未绑定时云端返回 22081 → 返回 False 交给 reauth 流程。
        """
        now = pytime.monotonic()
        if now - getattr(client, "_last_renew_ts", 0) < 60:
            return False
        dev = entry.data.get("device_id")
        if not dev:
            return False
        client._last_renew_ts = now
        try:
            new_token = await hass.async_add_executor_job(client.renew_token)
        except IMCloudError as e:
            _LOGGER.warning("IM token 自动续期失败(%s %s)，转入重新认证", e.code, e.message)
            return False
        except Exception as e:
            _LOGGER.warning("IM token 自动续期异常(%s)，转入重新认证", e)
            return False
        if not new_token:
            return False
        client.token = new_token
        _LOGGER.info("IM token 已自动续期（deviceId %s），写回配置并重载", dev[:8])
        # async_update_entry 触发 update listener → reload，新 client 用新 token 重建
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "token": new_token}
        )
        return True

    def _stale_fallback(reason: str) -> dict:
        """取数失败时的托底：有上次成功快照就沿用，保持实体 available。

        车没真离线时网络抖动/云端超时很常见，直接 UpdateFailed 会让全部实体
        变 unavailable、数据中断。这里改为返回旧快照 + 陈旧标记；真离线由
        isOnLine 字段体现。仅首次拉取失败（没有快照）或陈旧超过硬上限才抛错。
        """
        nonlocal stale_since, stale_failures
        now = datetime.now(timezone.utc)
        if stale_since is None:
            stale_since = now
        stale_failures += 1
        aged = (now - last_good_at).total_seconds() if last_good_at else 0
        if not last_good_data or aged > STALE_HARD_LIMIT:
            raise UpdateFailed(f"{reason}（无可用缓存或已陈旧 {aged/60:.0f} 分钟）")
        snap = dict(last_good_data)
        snap["im_data_stale"] = True
        snap["im_data_stale_since"] = stale_since.isoformat(timespec="seconds")
        snap["im_data_stale_reason"] = reason
        snap["im_data_stale_count"] = stale_failures
        snap["im_last_success"] = last_good_at.isoformat(timespec="seconds") if last_good_at else None
        _LOGGER.warning("IM 车况取数失败，沿用缓存托底(第%d次, 陈旧%.1f分钟): %s",
                        stale_failures, aged / 60, reason)
        return snap

    async def _async_update_data() -> dict:
        nonlocal stone_cache_ts, last_good_data, last_good_at, stale_since, stale_failures
        try:
            data = await hass.async_add_executor_job(client.get_status, vin)
        except IMCloudError as e:
            if e.is_auth:
                # 先用固定 deviceId 自动续期；成功则 reload 会用新 token 重建 client
                if await _async_try_renew_token():
                    raise UpdateFailed("token 已自动续期，正在重载") from e
                raise ConfigEntryAuthFailed("token 已失效，请重新认证") from e
            return _stale_fallback(str(e))
        except Exception as e:
            return _stale_fallback(str(e))
        cat = data.get("category") or {}
        if not cat:
            return _stale_fallback("车况数据为空")
        # watch 端点兜底：v6 车况有缓存滞后（实测停止充电后 hvBattery.bmsChargeStatus
        # 变 None 滞后 2 分钟以上），用 watch shadowData 逐键补齐 v6 缺失（None）字段。
        # 仅填同名键且 v6 值为 None 的位置，失败不影响主数据。
        try:
            shadow = await hass.async_add_executor_job(client.watch_fallback, vin)
            shadow_time = shadow.pop("_updateTime", None)
            filled = []
            for blk, sub in shadow.items():
                tgt = cat.get(blk)
                if not isinstance(tgt, dict):
                    tgt = cat.setdefault(blk, {})
                for k, v in sub.items():
                    if v is not None and tgt.get(k) is None:
                        tgt[k] = v
                        filled.append(f"{blk}.{k}")
            data["watch_shadow"] = {
                "blocks": sorted(shadow.keys()),
                "updateTime": shadow_time,
                "filled": filled,
            }
            if filled:
                _LOGGER.debug("watch 兜底补齐 %d 个字段: %s", len(filled), ", ".join(filled[:8]))
        except Exception as e:
            _LOGGER.debug("watch 兜底获取失败（不影响其他数据）: %s", e)
        # 里程/陪伴统计（planet 通道），失败不影响主数据
        try:
            mileage = await hass.async_add_executor_job(client.get_mileage, vin)
            if mileage:
                data["mileage"] = mileage
        except Exception as e:
            _LOGGER.debug("里程统计获取失败（不影响其他数据）: %s", e)
        # 行程/能耗/日里程/月里程（planet 通道，5 分钟节流；失败不影响车况）
        try:
            journey = await hass.async_add_executor_job(client.get_journey_overview, vin)
            if journey:
                data["journey"] = journey
        except Exception as e:
            _LOGGER.debug("行程能耗统计获取失败（不影响其他数据）: %s", e)
        # 账户信息（积分/签到状态），失败不影响主数据
        try:
            home = await hass.async_add_executor_job(client.get_home_info)
            if home:
                data["home_info"] = home
        except Exception as e:
            _LOGGER.debug("账户信息获取失败（不影响其他数据）: %s", e)
        # OTA 待升级信息（只读 versionContent；平时 30 分钟节流，升级中 60 秒刷新进度）
        # 升级日志（queryByShareId）只在待升级状态或版本链接变化时拉一次，避免每轮打外部接口
        now_mono = pytime.monotonic()
        ota_cache = getattr(client, "_ota_cache", {}) or {}
        try:
            ota_in_progress = bool(
                ota_cache.get("progressing")
                or ota_cache.get("upgrading")
                or int(ota_cache.get("otaStatus") or 0) == OTA_STATUS_PROCESSING
            )
        except (TypeError, ValueError):
            ota_in_progress = bool(ota_cache.get("progressing") or ota_cache.get("upgrading"))
        ota_interval = 60 if ota_in_progress else 1800
        if now_mono - getattr(client, "_ota_ts", 0) >= ota_interval or "ota" not in data:
            try:
                ota = await hass.async_add_executor_job(client.get_ota_info, vin)
                if ota:
                    vc_url = ota.get("versionContent") or ""
                    cache = getattr(client, "_ota_cache", {})
                    # 日志正文：有链接且链接变化或无缓存时才拉
                    if vc_url and cache.get("versionContent") != vc_url:
                        notes = await hass.async_add_executor_job(
                            client.get_ota_release_notes, vc_url
                        )
                        if notes:
                            ota["release_notes"] = notes
                    elif vc_url and cache.get("release_notes"):
                        ota["release_notes"] = cache["release_notes"]
                    client._ota_cache = dict(ota)
                    client._ota_ts = now_mono
                    data["ota"] = ota
                elif getattr(client, "_ota_cache", None):
                    data["ota"] = dict(client._ota_cache)
            except Exception as e:
                _LOGGER.debug("OTA 信息获取失败（不影响其他数据）: %s", e)
                if getattr(client, "_ota_cache", None):
                    data["ota"] = dict(client._ota_cache)
        elif getattr(client, "_ota_cache", None):
            data["ota"] = dict(client._ota_cache)
        # 原石余额（两步加密链路，开销大）——30 分钟节流刷新，失败不影响主数据
        # 注：HA 启动早期网络未就绪时可能首次拉取失败，后续刷新会自动重试（成功才节流）
        now = pytime.monotonic()
        refreshed = False
        if now - getattr(client, "_stone_ts", 0) >= 1800:
            try:
                stone = await hass.async_add_executor_job(client.get_stone_info)
                if stone and stone.get("count") is not None:
                    stone_cache.clear()
                    stone_cache.update(stone)
                    stone_cache_ts = datetime.now()
                    client._stone_ts = now
                    refreshed = True
            except Exception as e:
                _LOGGER.debug("原石获取失败（沿用上次缓存）: %s", e)
        # 托底：每轮重建的 data 若本轮没刷新成功，回填缓存，避免原石变 unknown
        if stone_cache:
            data["stone"] = dict(stone_cache)
            data["stone_fresh"] = refreshed
            data["stone_cache_ts"] = stone_cache_ts
        # 取数成功：刷新车况快照与新鲜度标记（数据新鲜度实体据此画历史曲线）
        last_good_data = dict(data)
        last_good_at = datetime.now(timezone.utc)
        stale_since = None
        stale_failures = 0
        data["im_data_stale"] = False
        data["im_last_success"] = last_good_at.isoformat(timespec="seconds")
        # 通道决策：活跃→实时推送 + 原间隔轮询；静默→关推送 + 慢速轮询
        active = channel_active(data)
        push_client = hass.data[DOMAIN][entry.entry_id].get("push") if entry.entry_id in hass.data.get(DOMAIN, {}) else None
        if push_client:
            hass.async_create_task(push_client.set_active(active))
        interval = entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL)
        if ota_in_progress:
            # 升级中车机静默也要持续刷新进度，不能被 IDLE_POLL_SECONDS 拖到 5 分钟
            coordinator.update_interval = timedelta(seconds=min(interval, 60))
        else:
            coordinator.update_interval = timedelta(seconds=interval if active else max(IDLE_POLL_SECONDS, interval))
        return data

    try:
        coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{vin[-6:]}",
            update_method=_async_update_data,
            update_interval=timedelta(seconds=entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL)),
        )
    except TypeError:
        coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{vin[-6:]}",
            update_method=_async_update_data,
            update_interval=timedelta(seconds=entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL)),
        )
    await coordinator.async_config_entry_first_refresh()

    store = hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "vin": vin,
        "hass": hass,
        "entry": entry,
        "esphome_entities": normalize_esphome_entities(entry.data.get("esphome_entities")),
    }

    # ---- 多车：一个 entry（账号）下挂 N 辆车，每车独立 client+coordinator+store ----
    # 主车（vin）复用上面完整 store（含 MQTT/推送/续期）；额外车用精简 helper。
    vins = entry.data.get("vins") or [vin]
    # 去重保序
    vins = list(dict.fromkeys([v for v in vins if v]))
    if vin not in vins:
        vins.insert(0, vin)
    vehicles: dict[str, dict] = {vin: store}
    for extra_vin in vins:
        if extra_vin == vin:
            continue
        try:
            vstore = await _build_vehicle_store(
                hass, entry, extra_vin, entry.data["token"]
            )
            vehicles[extra_vin] = vstore
            _LOGGER.info("IM 多车：已为 %s 建立独立数据通道", extra_vin)
        except ConfigEntryAuthFailed:
            raise
        except Exception as e:
            _LOGGER.warning("IM 多车：车辆 %s 初始化失败（跳过）: %s", extra_vin, e)
    store["vehicles"] = vehicles
    store["vins"] = vins
    _LOGGER.info("IM 集成加载 %d 辆车: %s", len(vins), ", ".join(vins))

    # Web 页单段行程详情接口（只注册一次；视图内部按当前 entry 找 client）
    if not hass.data[DOMAIN].get("_trip_detail_view_registered"):
        try:
            hass.http.register_view(ZhijiTripDetailView(hass))
            hass.data[DOMAIN]["_trip_detail_view_registered"] = True
        except Exception as e:
            _LOGGER.debug("行程详情 HTTP 视图注册失败: %s", e)

    # 记录最近一次控车结果（供实体展示 pending/失败原因）
    store["last_control"] = {}

    # ---- 局域网 MQTT 多车链路（车机 8883）----
    # 候选 IP = 用户手填列表 + 内置兜底（mDNS / 热点网关）。每辆车一条固定 ImLink，
    # 由 MqttRoutingManager 周期性探测每个 IP 的 VIN，动态分配给对应的车。
    # MAC 用 entry_id + VIN 派生：稳定（重启不变、不累积名额）、且每车不同互不干扰。
    from .mqtt_routing import BUILTIN_HOSTS, MqttRoutingManager

    configured_hosts = (
        entry.data.get("mqtt_hosts")
        or entry.options.get("mqtt_hosts")
        or []
    )
    legacy_host = entry.data.get("mqtt_host") or entry.options.get("mqtt_host")
    if isinstance(configured_hosts, str):
        configured_hosts = [h.strip() for h in configured_hosts.replace(",", " ").split() if h.strip()]
    host_candidates = list(dict.fromkeys([*configured_hosts, *BUILTIN_HOSTS]))
    if legacy_host and legacy_host not in host_candidates:
        host_candidates.insert(0, legacy_host)

    links: dict[str, ImLink] = {}
    for v, vstore in vehicles.items():
        v_mac = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"zhiji-im-{entry.entry_id}-{v}"))
        # 初始 host 给第一个候选，路由协调器启动后会立刻探测并纠正
        init_host = host_candidates[0] if host_candidates else "192.168.100.1"
        vlink = ImLink(hass, vstore, init_host, mac=v_mac)
        vstore["link"] = vlink
        links[v] = vlink
        # 只起慢轮询循环（空调/音乐/歌词），不立即连 MQTT；
        # 由路由协调器探测到 VIN 后统一连接，避免多车初期连错 IP 串数据。
        await vlink.async_start(connect=False)
    store["mqtt_links"] = links

    router = MqttRoutingManager(hass, host_candidates, links)
    store["mqtt_router"] = router
    await router.async_start()
    _LOGGER.info(
        "IM 局域网 MQTT 多车链路已配置：%d 辆车，候选地址 %s（每车稳定 MAC）",
        len(links), ", ".join(host_candidates),
    )

    # 实时推送通道（官方 App 同款 WS）：车况活跃时连接推送，静默时自动断开只留慢速轮询
    push = ZhijiPushClient(
        hass, entry, coordinator, vin,
        entry.data.get("account_id") or "", entry.data["token"], store,
        decide_active=channel_active,
    )
    store["push"] = push
    if channel_active(coordinator.data or {}):
        hass.async_create_task(push.set_active(True))

    await cleanup_removed_proxies(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # send_command 已移到 async_setup 全局注册（admin-only，按 VIN 选车），此处不再注册。
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        store = hass.data[DOMAIN].pop(entry.entry_id, None)
        if store:
            router = store.get("mqtt_router")
            if router:
                await router.async_stop()
            for vlink in (store.get("mqtt_links") or {}).values():
                await vlink.async_stop()
            # 兼容旧 store 单 link
            if store.get("link") and not store.get("mqtt_links"):
                await store["link"].async_stop()
            if store.get("push"):
                await store["push"].stop()
    # send_command 在 async_setup 全局注册，不随单个条目卸载而移除。
    return unload_ok
