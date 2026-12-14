"""车门锁实体（锁车/解锁，双通道指令链）."""
from __future__ import annotations

import logging

from homeassistant.components.lock import LockEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOCK_STATE_LOCKED
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        async_add([ZhijiLock(vstore)])

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
class ZhijiLock(CoordinatorEntity, LockEntity):
    _attr_has_entity_name = True
    _attr_name = "车门锁"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_unique_id = f"{store['vin']}_lock"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _lock_state(self):
        return ((self.coordinator.data or {}).get("category") or {}).get("lock") or {}

    @property
    def is_locked(self) -> bool | None:
        st = self._lock_state.get("vehLockingState")
        if st is None:
            return None
        return st == LOCK_STATE_LOCKED

    @property
    def extra_state_attributes(self):
        last = self._hass_data.get("last_control") or {}
        return {
            "vehLockingState": self._lock_state.get("vehLockingState"),
            "最近指令": last.get("command"),
            "最近指令结果": str((last.get("result") or {}).get("resultCode") or ""),
            "指令排队中": last.get("pending"),
        }

    async def async_lock(self, **kwargs) -> None:
        await self._send("RMT_LOCK_UNLOCK", "1")

    async def async_unlock(self, **kwargs) -> None:
        await self._send("RMT_LOCK_UNLOCK", "2")

    async def _send(self, cmd: str, value: str) -> None:
        # 主通道 control3（手表签名），22185 排队视为待验证
        try:
            r = await self.hass.async_add_executor_job(
                lambda: self._client.control(self._vin, cmd, value, use_control3=True)
            )
        except Exception as e:
            _LOGGER.error("锁控指令失败: %s", e)
            raise HomeAssistantError(f"锁控指令失败: {e}") from e
        self._hass_data["last_control"] = {"command": cmd, "value": value, **r}
        rc = str((r.get("result") or {}).get("resultCode") or "")
        if not r.get("pending") and rc not in ("200", "0"):
            raise HomeAssistantError(
                f"锁控指令被拒绝({rc})：{(r.get('result') or {}).get('message')}"
            )
        await self.coordinator.async_request_refresh()
