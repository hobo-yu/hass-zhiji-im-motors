"""number 实体：充电限值（车端 40-100%）、冰箱工作时长."""
from __future__ import annotations

import logging

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .proxy import add_proxies, get_vehicle_stores
from .const import (
    CHARGE_LIMIT_CMD,
    CHARGE_LIMIT_MAX,
    CHARGE_LIMIT_MIN,
    DOMAIN,
    FRIDGE_DURATION_DEFAULT,
    FRIDGE_DURATION_MAX,
    FRIDGE_DURATION_MIN,
    SEAT_BITMASK,
    SEAT_HEATING_CMD,
    SEAT_STATE_FIELD,
    SEAT_VENT_CMD,
)

_LOGGER = logging.getLogger(__name__)


def _disable_legacy_seat_numbers(hass: HomeAssistant, vin: str) -> None:
    """座椅加热/通风已改由 select 平台接管（MQTT 主 / 云端备）。

    旧 number 滑块不再创建；已注册的旧条目标记为集成禁用（可在实体页手动重新启用，
    不影响已有引用），避免同一功能在界面上出现两套控件。
    """
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    for pos in SEAT_BITMASK:
        for func in ("heat", "vent"):
            if func == "vent" and pos not in SEAT_VENT_SUPPORTED:
                continue
            eid = reg.async_get_entity_id("number", DOMAIN, f"{vin}_seat_{pos}_{func}")
            if not eid:
                continue
            entry = reg.async_get(eid)
            if entry and entry.disabled_by is None:
                reg.async_update_entity(
                    eid, disabled_by=er.RegistryEntryDisabler.INTEGRATION
                )
                _LOGGER.info("已停用旧的座椅 number 实体（改由 select 接管）：%s", eid)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add: AddEntitiesCallback
) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        entities: list = [ChargingLimitNumber(vstore), FridgeDurationNumber(vstore)]
        if vstore.get("link"):
            # 只有新的 select 平台就位时才停用旧滑块（否则会一个都不剩）
            _disable_legacy_seat_numbers(hass, vstore["vin"])
        else:
            for pos in SEAT_BITMASK:
                for func in ("heat", "vent"):
                    if func == "vent" and pos not in SEAT_VENT_SUPPORTED:
                        continue  # 三排无通风
                    entities.append(SeatLevelNumber(vstore, pos, func))
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "number")



class ZhijiNumberBase(CoordinatorEntity, NumberEntity):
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
        self._optimistic: float | None = None

    def _send_control(self, ctype: str, value: str, device: str = "ANDROID") -> None:
        def _job():
            try:
                r = self._client.control(
                    self._vin, ctype, value, use_control3=True, operate_device=device
                )
            except Exception as e:
                _LOGGER.error("%s 指令失败: %s", self._attr_name, e)
                self._optimistic = None
                self.schedule_update_ha_state()
                return
            self._hass_data["last_control"] = {"command": ctype, "value": value, **r}
            self.schedule_update_ha_state()

        self.hass.async_add_executor_job(_job)


class ChargingLimitNumber(ZhijiNumberBase):
    """充电限值（%）：电量达限值后自动停止充电。control3 RMT_CHARGE_CUT_OFF_POWER."""

    _attr_native_min_value = CHARGE_LIMIT_MIN
    _attr_native_max_value = CHARGE_LIMIT_MAX
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:current-ac"

    def __init__(self, store: dict):
        super().__init__(store, "充电限值", "charge_limit")

    @property
    def native_value(self) -> float | None:
        ic = ((self.coordinator.data or {}).get("category") or {}).get("imcuCharge") or {}
        v = ic.get("imcuChrgTrgtSOCDspCmd")
        real = float(v) if v is not None else None
        if self._optimistic is not None:
            # 车端已确认一致 → 清除乐观值，恢复跟随车况
            if real is not None and real == self._optimistic:
                self._optimistic = None
            else:
                return self._optimistic
        return real

    async def async_set_native_value(self, value: float) -> None:
        pct = int(value)
        pct = max(CHARGE_LIMIT_MIN, min(CHARGE_LIMIT_MAX, pct))
        self._optimistic = float(pct)
        self._send_control(CHARGE_LIMIT_CMD, str(pct))
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class FridgeDurationNumber(ZhijiNumberBase):
    """冰箱连续工作时长（小时）：作为冰箱 climate 开启指令的时长分量。"""

    _attr_native_min_value = FRIDGE_DURATION_MIN
    _attr_native_max_value = FRIDGE_DURATION_MAX
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, store: dict):
        super().__init__(store, "冰箱工作时长", "fridge_duration")
        store.setdefault("fridge_duration", FRIDGE_DURATION_DEFAULT)

    @property
    def native_value(self) -> float:
        return float(self._hass_data.get("fridge_duration") or FRIDGE_DURATION_DEFAULT)

    async def async_set_native_value(self, value: float) -> None:
        v = max(FRIDGE_DURATION_MIN, min(FRIDGE_DURATION_MAX, value))
        self._hass_data["fridge_duration"] = float(v)
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return True


SEAT_POSITION_LABEL = {
    "driver": "主驾",
    "passenger": "副驾",
    "rear_left": "二排左",
    "rear_right": "二排右",
    "third_left": "三排左",
    "third_right": "三排右",
}
# 三排仅支持加热（无通风）
SEAT_VENT_SUPPORTED = {"driver", "passenger", "rear_left", "rear_right"}


class SeatLevelNumber(ZhijiNumberBase):
    """座椅加热/通风档位滑块（0=关 1/2/3），三方 App 同款指令：
    control3 + SEAT_HEATING/SEAT_VENT，value="{档位}:{座位位码}"。"""

    _attr_native_min_value = 0
    _attr_native_max_value = 3
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, store: dict, pos: str, func: str):
        self._pos = pos
        self._func = func
        label = SEAT_POSITION_LABEL[pos]
        zh = "加热" if func == "heat" else "通风"
        super().__init__(store, f"{label}座椅{zh}", f"seat_{pos}_{func}")
        self._attr_icon = "mdi:fire" if func == "heat" else "mdi:fan"

    @property
    def native_value(self) -> float | None:
        seat = ((self.coordinator.data or {}).get("category") or {}).get("seat") or {}
        real = seat.get(SEAT_STATE_FIELD[(self._pos, self._func)])
        if self._optimistic is not None:
            if real is not None and float(real) == self._optimistic:
                self._optimistic = None  # 车端已确认，清除乐观值
            else:
                return self._optimistic
        return float(real) if real is not None else None

    async def async_set_native_value(self, value: float) -> None:
        level = int(max(0, min(3, value)))
        self._optimistic = float(level)
        mask = SEAT_BITMASK[self._pos]
        cmd = SEAT_HEATING_CMD if self._func == "heat" else SEAT_VENT_CMD
        self._send_control(cmd, f"{level}:{mask}")
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success
