"""time 实体：慢充预约充电开始/结束时间（BOOKING_CHARGING_SETTINGS, v3 通道）."""
from __future__ import annotations

import logging
from datetime import time as dt_time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BOOKING_CMD, BOOKING_VALUE_OFF, BOOKING_VALUE_ON, DOMAIN
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)


def _int_or_none(value):
    """车端时段字段转 int；缺失/非数字返回 None（0 点是合法值，不用 0 兜底）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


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

    def _current_pair(self) -> tuple[dt_time | None, dt_time | None]:
        """车端当前预约时段；字段缺失返回 None（0 点是合法值，绝不用默认值伪造）。"""
        c = self._charge
        sh = _int_or_none(c.get("imcuReserStHourDspCmd"))
        sm = _int_or_none(c.get("imcuReserStMinuteDspCmd"))
        eh = _int_or_none(c.get("imcuReserSpHourDspCmd"))
        em = _int_or_none(c.get("imcuReserSpMinuteDspCmd"))
        if None in (sh, sm, eh, em) or not (0 <= sh <= 23) or not (0 <= eh <= 23) \
                or not (0 <= sm <= 59) or not (0 <= em <= 59):
            return None, None
        return dt_time(sh, sm), dt_time(eh, em)

    def _booking_enabled(self) -> bool:
        """当前预约开关状态（1=开）；缺失时按“关”处理，避免误开启。"""
        v = _int_or_none(self._charge.get("imcuReserCtrlDspCmd"))
        return v == 1

    async def _send_booking(self, start: dt_time, end: dt_time) -> None:
        # 保留当前开/关状态：只改时间不应顺带开启预约充电。
        tpl = BOOKING_VALUE_ON if self._booking_enabled() else BOOKING_VALUE_OFF
        value = tpl.format(sh=start.hour, sm=start.minute, eh=end.hour, em=end.minute)
        # 三方 App 同款：v3 通道 + IOS 设备；失败回退 ANDROID
        def _job():
            r = None
            err: Exception | None = None
            for dev in ("IOS", "ANDROID"):
                try:
                    r = self._client.control(
                        self._vin, BOOKING_CMD, value,
                        use_control3=False, operate_device=dev, wake_first=False,
                    )
                except Exception as e:
                    _LOGGER.error("预约充电指令失败: %s", e)
                    err = e
                    continue
                rc = str((r.get("result") or {}).get("resultCode") or "")
                if rc in ("200", "0"):
                    err = None
                    break
            return r, err

        r, err = await self.hass.async_add_executor_job(_job)
        if err is not None:
            self._optimistic = None
            raise HomeAssistantError(f"预约充电时间写入失败: {err}") from err
        if r:
            self._hass_data["last_control"] = {"command": BOOKING_CMD, "value": value, **r}
        self.async_write_ha_state()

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
        s, _ = self._current_pair()
        if self._optimistic is not None:
            if s is not None and s == self._optimistic:
                self._optimistic = None  # 车端已确认
            else:
                return self._optimistic
        return s

    async def async_set_value(self, value: dt_time) -> None:
        _, end = self._current_pair()
        if end is None:
            raise HomeAssistantError(
                "车端未上报完整的预约结束时间，为免写错时段已取消；"
                "请先在车机或 App 里设置一次预约时间后重试。"
            )
        self._optimistic = value
        await self._send_booking(value, end)


class BookingEndTime(BookingTimeBase):
    _attr_name = "预约充电结束时间"
    _attr_icon = "mdi:clock-end"

    def __init__(self, store: dict):
        super().__init__(store, "预约充电结束时间", "booking_end")

    @property
    def native_value(self) -> dt_time | None:
        _, e = self._current_pair()
        if self._optimistic is not None:
            if e is not None and e == self._optimistic:
                self._optimistic = None  # 车端已确认
            else:
                return self._optimistic
        return e

    async def async_set_value(self, value: dt_time) -> None:
        start, _ = self._current_pair()
        if start is None:
            raise HomeAssistantError(
                "车端未上报完整的预约开始时间，为免写错时段已取消；"
                "请先在车机或 App 里设置一次预约时间后重试。"
            )
        self._optimistic = value
        await self._send_booking(start, value)
