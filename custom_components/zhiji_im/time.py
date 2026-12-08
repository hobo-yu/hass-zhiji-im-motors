"""time 实体：慢充预约充电开始/结束时间（BOOKING_CHARGING_SETTINGS, v3 通道）."""
from __future__ import annotations

import logging
from datetime import time as dt_time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BOOKING_CMD, BOOKING_VALUE_ON, DOMAIN
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add: AddEntitiesCallback
) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        async_add([BookingStartTime(vstore), BookingEndTime(vstore)])

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
class BookingTimeBase(CoordinatorEntity, TimeEntity):
    _attr_has_entity_name = True

    def __init__(self, store: dict, name: str, key: str):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._optimistic: dt_time | None = None

    # 当前预约时段（车端值）
    @property
    def _charge(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("imcuCharge") or {}

    def _current_pair(self) -> tuple[dt_time, dt_time]:
        c = self._charge
        sh = int(c.get("imcuReserStHourDspCmd") or 22)
        sm = int(c.get("imcuReserStMinuteDspCmd") or 0)
        eh = int(c.get("imcuReserSpHourDspCmd") or 6)
        em = int(c.get("imcuReserSpMinuteDspCmd") or 0)
        return dt_time(sh, sm), dt_time(eh, em)

    def _send_booking(self, start: dt_time, end: dt_time) -> None:
        value = BOOKING_VALUE_ON.format(sh=start.hour, sm=start.minute, eh=end.hour, em=end.minute)
        # 三方 App 同款：v3 通道 + IOS 设备；失败回退 ANDROID
        def _job():
            r = None
            for dev in ("IOS", "ANDROID"):
                try:
                    r = self._client.control(
                        self._vin, BOOKING_CMD, value,
                        use_control3=False, operate_device=dev, wake_first=False,
                    )
                except Exception as e:
                    _LOGGER.error("预约充电指令失败: %s", e)
                    return
                rc = str((r.get("result") or {}).get("resultCode") or "")
                if rc in ("200", "0"):
                    break
            if r:
                self._hass_data["last_control"] = {"command": BOOKING_CMD, "value": value, **r}
            self.schedule_update_ha_state()

        self.hass.async_add_executor_job(_job)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class BookingStartTime(BookingTimeBase):
    _attr_name = "预约充电开始时间"
    _attr_icon = "mdi:clock-start"

    def __init__(self, store: dict):
        super().__init__(store, "预约充电开始时间", "booking_start")

    @property
    def native_value(self) -> dt_time | None:
        if self._optimistic:
            return self._optimistic
        s, _ = self._current_pair()
        return s

    async def async_set_value(self, value: dt_time) -> None:
        _, end = self._current_pair()
        self._optimistic = value
        self._send_booking(value, end)
        self.async_write_ha_state()


class BookingEndTime(BookingTimeBase):
    _attr_name = "预约充电结束时间"
    _attr_icon = "mdi:clock-end"

    def __init__(self, store: dict):
        super().__init__(store, "预约充电结束时间", "booking_end")

    @property
    def native_value(self) -> dt_time | None:
        if self._optimistic:
            return self._optimistic
        _, e = self._current_pair()
        return e

    async def async_set_value(self, value: dt_time) -> None:
        start, _ = self._current_pair()
        self._optimistic = value
        self._send_booking(start, value)
        self.async_write_ha_state()
