"""cover 平台：天幕遮阳帘（前/后，MQTT 闭环定位）+ 后备箱尾门（云端 control3）+ ESPHome 实体代理。"""
from __future__ import annotations

import logging
import time as pytime

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    TAILGATE_CLOSE,
    TAILGATE_CMD,
    TAILGATE_OPEN,
    TAILGATE_TRAVEL_SECONDS,
)
from .proxy import add_proxies, get_vehicle_stores

_LOGGER = logging.getLogger(__name__)

SHADES = {
    "front": "遮阳帘·前排",
    "rear": "遮阳帘·后排",
}

MOVING = ("AutoOpening", "AutoCloseing", "MannulOpening", "MannulCloseing")


async def async_setup_entry(hass: HomeAssistant, entry, async_add) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        entities = []
        if vstore.get("link"):
            entities = [ShadeCover(vstore, side, name) for side, name in SHADES.items()]
        # 后备箱尾门：走云端 control3，只要云端 client 在就挂载（不依赖 MQTT 链路）
        if vstore.get("client"):
            entities.append(TailgateCover(vstore))
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "cover")


class ShadeCover(CoverEntity):
    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, store: dict, side: str, name: str):
        self._store = store
        self._link = store["link"]
        self._side = side
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_shade_{side}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        self._unsub = self._link.add_listener(self._on_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()

    def _state(self) -> dict:
        return self._link.shade.get(self._side) or {}

    @property
    def available(self) -> bool:
        return self._link.available

    @property
    def current_cover_position(self) -> int | None:
        return self._state().get("pct")

    @property
    def is_closed(self) -> bool | None:
        pct = self.current_cover_position
        return None if pct is None else pct == 0

    @property
    def is_opening(self) -> bool:
        return self._state().get("status") in ("AutoOpening", "MannulOpening")

    @property
    def is_closing(self) -> bool:
        return self._state().get("status") in ("AutoCloseing", "MannulCloseing")

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "车端状态": self._state().get("status"),
            "MQTT在线": self._link.available,
            "过冲补偿": 4 if self._side == "front" else 1,
        }

    async def async_open_cover(self, **kwargs) -> None:
        await self._link.async_shade_action(self._side, "AutoOpening")
        self.async_write_ha_state()

    async def async_close_cover(self, **kwargs) -> None:
        await self._link.async_shade_action(self._side, "AutoCloseing")
        self.async_write_ha_state()

    async def async_stop_cover(self, **kwargs) -> None:
        await self._link.async_shade_action(self._side, "Stop")
        self.async_write_ha_state()

    async def async_set_cover_position(self, **kwargs) -> None:
        pos = int(kwargs[ATTR_POSITION])
        # 闭环定位耗时可达数十秒：放到后台任务，避免服务调用阻塞
        self.hass.async_create_task(self._link.async_shade_set_position(self._side, pos))
        self.async_write_ha_state()


class TailgateCover(CoordinatorEntity, CoverEntity):
    """后备箱尾门（device_class=door）：云端 control3 + RMT_TAILGATE。

    云端状态 trunkOpenStatus 只有开/关两态、且更新滞后（TBox 上报延迟），
    因此指令发出后设一个乐观窗口，期间显示目标态，避免按钮立即弹回。
    """

    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.DOOR
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_name = "后备箱尾门"
        self._attr_unique_id = f"{store['vin']}_tailgate"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        # 乐观窗口：目标态 + 到期时间；None 表示跟随车况
        self._optimistic_closed: bool | None = None
        self._optimistic_until = 0.0

    @property
    def _trunk_value(self):
        return (((self.coordinator.data or {}).get("category") or {}).get("door") or {}).get(
            "trunkOpenStatus"
        )

    @property
    def is_closed(self) -> bool | None:
        # 乐观窗口内优先显示目标态
        if self._optimistic_closed is not None and pytime.time() < self._optimistic_until:
            return self._optimistic_closed
        v = self._trunk_value
        if v is None:
            return None
        try:
            return int(v) == 0  # 0=关，1=开
        except (TypeError, ValueError):
            return None

    @property
    def _car_started(self) -> bool:
        basic = ((self.coordinator.data or {}).get("category") or {}).get("basic") or {}
        return basic.get("usgMd") == 3

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self._trunk_value is not None

    @property
    def supported_features(self) -> CoverEntityFeature:
        # 车辆启动时保留状态展示，但隐藏开/关按钮；服务调用仍会给出明确错误。
        return CoverEntityFeature(0) if self._car_started else self._attr_supported_features

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "车端状态": self._trunk_value,
            "控制可用": not self._car_started,
            "不可用原因": "车辆已启动，远程尾门需下电" if self._car_started else None,
            "乐观窗口": (
                "开" if self._optimistic_closed is False
                else "关" if self._optimistic_closed is True else "-"
            ) if pytime.time() < self._optimistic_until else "-",
            "说明": "关指令在人或物靠近时会被车端防夹策略拒绝（安全策略）",
        }

    async def _send(self, value: str, optimistic_closed: bool) -> None:
        if self._car_started:
            raise HomeAssistantError(
                "车辆已启动：远程尾门控制要求车辆下电（车端限制）。"
                "请熄火后再操作。"
            )

        def _do():
            return self._client.control(
                self._vin, TAILGATE_CMD, value,
                use_control3=True, operate_device="ANDROID",
            )

        try:
            r = await self.hass.async_add_executor_job(_do)
        except Exception as e:  # noqa: BLE001
            raise HomeAssistantError(f"尾门指令失败: {e}") from e
        rc = str((r.get("result") or {}).get("resultCode") or "")
        pending = bool(r.get("pending"))
        if rc not in ("200", "0") and not pending:
            raise HomeAssistantError(
                f"尾门指令被拒绝({rc})：{(r.get('result') or {}).get('message')}"
            )
        self._hass_data["last_control"] = {"command": TAILGATE_CMD, "value": value, **r}
        #  optimistic 窗口 + 触发刷新
        self._optimistic_closed = optimistic_closed
        self._optimistic_until = pytime.time() + TAILGATE_TRAVEL_SECONDS
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_open_cover(self, **kwargs) -> None:
        await self._send(TAILGATE_OPEN, optimistic_closed=False)

    async def async_close_cover(self, **kwargs) -> None:
        await self._send(TAILGATE_CLOSE, optimistic_closed=True)
