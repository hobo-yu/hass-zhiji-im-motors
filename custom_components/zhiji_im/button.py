"""按钮实体：车窗通风、鸣笛闪灯.

车窗全开/全关已合并为 switch（车窗开关）；座椅滑块/方向盘/冰箱/充电/上下电均已改对应实体。
"""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .proxy import add_proxies, get_vehicle_stores
from .const import DOMAIN, FLASH_V3, FLASH_LIGHT, WINDOW_VENT

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        buttons = [
            ZhijiButton(vstore, "车窗通风", "window_vent", [(True, "RMT_WINDOW", WINDOW_VENT), (False, "WINDOW_SWITCH", "3")]),
            ZhijiButton(vstore, "鸣笛闪灯", "flash", [FLASH_LIGHT, FLASH_V3], icon="mdi:volume-high"),
            DailySignButton(vstore),
            OtaUpgradeButton(vstore),
        ]
        async_add(buttons)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "button")


class DailySignButton(CoordinatorEntity, ButtonEntity):
    """每日签到按钮：POST /api/csop-unify/user-sign/sign（账号级，服务端幂等）."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-check"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._store = store
        self._client = store["client"]
        self._attr_name = "每日签到"
        self._attr_unique_id = f"{store['vin']}_daily_sign"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def extra_state_attributes(self) -> dict:
        home = (self.coordinator.data or {}).get("home_info") or {}
        attrs = {"数据来源": "POST /api/csop-unify/user-sign/sign"}
        if home.get("signDays") is not None:
            attrs["累计签到天数"] = home.get("signDays")
        if home.get("points") is not None:
            attrs["当前积分"] = home.get("points")
        return attrs

    async def async_press(self) -> None:
        try:
            dto = await self.hass.async_add_executor_job(self._client.daily_sign)
        except Exception as e:
            raise HomeAssistantError(f"每日签到失败: {e}") from e
        _LOGGER.info("智己: 每日签到成功 %s", dto)
        await self.coordinator.async_request_refresh()



class ZhijiButton(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, store: dict, name: str, key: str, chain: list, icon: str | None = None, warn: str | None = None, device: str | None = None):
        super().__init__(store["coordinator"])
        self._device = device
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._chain = chain
        self._warn = warn
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_{key}"
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    async def async_press(self) -> None:
        if self._warn:
            _LOGGER.warning("智己: %s — %s", self._attr_name, self._warn)
        try:
            if self._device:
                def _send_with_device():
                    r = {"result": {}, "pending": False, "eventId": ""}
                    for use3, ctype, value in self._chain:
                        r = self._client.control(
                            self._vin, ctype, value, use_control3=use3, operate_device=self._device
                        )
                        rc = str((r.get("result") or {}).get("resultCode") or "")
                        if rc in ("200", "0"):
                            break
                    return r
                r = await self.hass.async_add_executor_job(_send_with_device)
            else:
                r = await self.hass.async_add_executor_job(
                    lambda: self._client.control_chain(self._vin, self._chain)
                )
        except Exception as e:
            raise HomeAssistantError(f"{self._attr_name} 指令失败: {e}") from e
        self._hass_data["last_control"] = {
            "command": self._chain[0][1], "value": self._chain[0][2], **r
        }
        rc = str((r.get("result") or {}).get("resultCode") or "")
        if r.get("pending"):
            _LOGGER.info("智己: %s 排队中(22185, TBox深睡延迟执行)，稍后刷新验证", self._attr_name)
        elif rc not in ("200", "0"):
            raise HomeAssistantError(f"{self._attr_name} 被拒绝({rc})：{(r.get('result') or {}).get('message')}")
        await self.coordinator.async_request_refresh()


class OtaUpgradeButton(CoordinatorEntity, ButtonEntity):
    """OTA 升级按钮：HA 内直接提交 /api/vus/v4/ota/operate。

    2026-12-01 官方 App 抓包实测：唯一写请求就是 POST /api/vus/v4/ota/operate，
    body 字段顺序参与签名，已用抓包值 1:1 验证 PHONE_SECRET 签名算法。
    按下按钮会直接提交“立即安装”，不再拉起官方 App Deep Link。
    """

    _attr_has_entity_name = True
    _attr_name = "OTA升级"
    _attr_icon = "mdi:update"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._store = store
        self._client = store["client"]
        self._vin = store["vin"]
        self._attr_unique_id = f"{store['vin']}_ota_upgrade"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def extra_state_attributes(self) -> dict:
        ota = (self.coordinator.data or {}).get("ota") or {}
        progress = ota.get("progressing") or {}
        new_version = ota.get("newVersion") or {}
        result = self._store.get("ota_upgrade_result") or {}
        attrs = {
            "当前版本": ota.get("version"),
            "目标版本": ota.get("otaVersion"),
            "任务ID": progress.get("taskId") or new_version.get("taskId") or ota.get("taskId"),
            "提交方式": "POST /api/vus/v4/ota/operate（官方 App 抓包实测）",
            "说明": (
                "按下按钮会直接提交立即安装请求；车辆需 P 档、电量>30%、"
                "不在公共充电桩、车内无人。升级过程不可终止，期间车辆无法行驶。"
            ),
        }
        if progress:
            attrs["升级进度"] = f"{progress.get('updProgress')}%"
            attrs["已耗时"] = (
                f"{int(progress.get('elapsedHours') or 0)}小时"
                f"{int(progress.get('elapsedMinutes') or 0)}分"
            )
            attrs["剩余时间"] = (
                f"{int(progress.get('remainHours') or 0)}小时"
                f"{int(progress.get('remainMinutes') or 0)}分"
            )
        if result:
            attrs["最近提交时间"] = result.get("time")
            attrs["最近提交结果"] = result.get("resultCode") or ("成功" if result.get("ok") else None)
            attrs["错误信息"] = result.get("error")
        return attrs

    async def async_press(self) -> None:
        import datetime as _dt

        # 1) 刷新只读 OTA 信息，取 taskId 与目标版本
        try:
            ota = await self.hass.async_add_executor_job(self._client.get_ota_info, self._vin) or {}
        except Exception as e:
            raise HomeAssistantError(f"刷新 OTA 信息失败: {e}") from e

        try:
            ota_status = int(ota.get("otaStatus"))
        except (TypeError, ValueError):
            ota_status = None
        if ota_status == 5 or ota.get("progressing") or ota.get("upgrading"):
            raise HomeAssistantError("OTA 升级已在进行中，请勿重复提交")

        progress = ota.get("progressing") or {}
        new_version = ota.get("newVersion") or {}
        task_id = progress.get("taskId") or new_version.get("taskId") or ota.get("taskId")
        prefix = ota.get("otaVersionPrefix") or ""
        version_no = ota.get("otaVersion") or ""
        postfix = ota.get("otaVersionPostfix") or ""
        target_version = ota.get("version") or " ".join(
            x for x in (prefix, version_no, postfix) if x
        )
        if not task_id or not target_version:
            raise HomeAssistantError("OTA 信息缺少 taskId 或目标版本，无法提交")

        result: dict = {
            "time": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "taskId": str(task_id),
            "targetVersion": target_version,
        }

        # 2) 唯一写请求：与官方 App 抓包一致的 /api/vus/v4/ota/operate
        try:
            res = await self.hass.async_add_executor_job(
                self._client.ota_operate, self._vin, task_id, target_version, 0
            )
        except Exception as e:
            result.update({"ok": False, "error": str(e)})
            self._store["ota_upgrade_result"] = result
            self._store["last_control"] = {"command": "OTA_OPERATE", **result}
            raise HomeAssistantError(f"OTA 提交失败: {e}") from e

        result.update(res)
        self._store["ota_upgrade_result"] = result
        self._store["last_control"] = {"command": "OTA_OPERATE", **result}

        if not res.get("ok"):
            raise HomeAssistantError(
                f"OTA 提交被拒绝({res.get('resultCode')})：{res.get('message')}"
            )

        _LOGGER.warning(
            "智己: 用户按下 OTA升级按钮，已提交立即安装 taskId=%s target=%s → %s %s",
            task_id, target_version, res.get("resultCode"), res.get("message"),
        )

        try:
            await self.hass.services.async_call(
                "persistent_notification", "create",
                {
                    "notification_id": "zhiji_ota_operate",
                    "title": "智己 OTA 升级已提交",
                    "message": (
                        f"目标版本 {target_version}，任务 {task_id}。"
                        f"云端返回 {res.get('resultCode')} {res.get('message')}。"
                        f"升级过程不可终止，期间车辆将无法行驶。"
                    ),
                },
                blocking=False,
            )
        except Exception as e:
            _LOGGER.debug("智己: OTA 持久通知失败: %s", e)

        await self.coordinator.async_request_refresh()
