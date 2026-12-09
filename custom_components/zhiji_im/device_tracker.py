"""device_tracker：车辆位置（HA 标准格式，用于地图/区域自动化）.

数据源：v6 车况 period.longitude/latitude（十进制度字符串）。
经纬度直接映射为 tracker 的标准属性，可直接被 zone / proximity / 地图卡片消费。
"""
from __future__ import annotations

import logging

from homeassistant.components.device_tracker.config_entry import TrackerEntity
from homeassistant.const import (
    ATTR_GPS_ACCURACY,
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    STATE_NOT_HOME,
    STATE_HOME,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        async_add([ZhijiVehicleTracker(vstore)])

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
class ZhijiVehicleTracker(CoordinatorEntity, TrackerEntity):
    """智己车辆位置追踪器（轮询云端车况，非实时）。"""

    _attr_has_entity_name = True
    _attr_name = "车辆位置"
    _attr_icon = "mdi:map-marker"
    _attr_should_poll = False

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._vin = store["vin"]
        self._attr_unique_id = f"{store['vin']}_tracker"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _period(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("period") or {}

    def _coord(self, key: str) -> float | None:
        v = self._period.get(key)
        if v in (None, ""):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    @property
    def latitude(self) -> float | None:
        return self._coord("latitude")

    @property
    def longitude(self) -> float | None:
        return self._coord("longitude")

    @property
    def source_type(self) -> str:
        return "gps"

    @property
    def location_accuracy(self) -> int:
        """云端未提供精度值；GPS 坐标按 30 米近似（zone 判断需留余量）。"""
        return 30

    @property
    def extra_state_attributes(self) -> dict:
        p = self._period
        return {
            "位置名称": p.get("position"),
            "位置名称来源": "watch 车况 period.position",
            "车速(km/h)": p.get("vehSpeed"),
            "航向": p.get("coOdntSysFmt"),
            "车况时间": ((self.coordinator.data or {}).get("category") or {}).get("updateTime"),
        }

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self.latitude is not None
