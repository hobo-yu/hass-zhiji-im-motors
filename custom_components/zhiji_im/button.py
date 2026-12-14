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
            # OTA 升级按钮已移除：无法真车确认 version/otaVersion 语义，
            # 直接刷写车辆固件风险过高（HACS 审核意见 10）。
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
