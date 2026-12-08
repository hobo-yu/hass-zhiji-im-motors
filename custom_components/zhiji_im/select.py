"""select 平台：座椅加热/通风档位、座椅按摩部位/模式/力度 + ESPHome 实体代理。"""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DOMAIN,
    MASSAGE_BODIES_DEFAULT,
    MASSAGE_MODES,
    MASSAGE_SEATS,
    MASSAGE_STRENGTHS_DEFAULT,
)
from .proxy import add_proxies, get_vehicle_stores

_LOGGER = logging.getLogger(__name__)

LEVELS = {"关闭": "off", "低": "low", "中": "mid", "高": "high"}
LEVEL_BACK = {v: k for k, v in LEVELS.items()}

# (座椅键, 中文名, 有加热, 有通风)
SEATS = [
    ("driver", "主驾", True, True),
    ("passenger", "副驾", True, True),
    ("rear_left", "二排左", True, True),
    ("rear_right", "二排右", True, True),
    ("third_left", "三排左", True, False),
    ("third_right", "三排右", True, False),
]


async def async_setup_entry(hass: HomeAssistant, entry, async_add) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        entities = []
        if vstore.get("link"):
            for seat, label, heat, vent in SEATS:
                if heat:
                    entities.append(SeatLevelSelect(vstore, seat, label, "heat"))
                if vent:
                    entities.append(SeatLevelSelect(vstore, seat, label, "vent"))
            # 座椅按摩（仅四座，全部走车机 MQTT）
            for seat, label in MASSAGE_SEATS:
                entities.append(MassageBodySelect(vstore, seat, label))
                entities.append(MassageModeSelect(vstore, seat, label))
                entities.append(MassageStrengthSelect(vstore, seat, label))
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "select")


class SeatLevelSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_options = list(LEVELS.keys())

    def __init__(self, store: dict, seat: str, label: str, kind: str):
        self._store = store
        self._link = store["link"]
        self._seat = seat
        self._kind = kind
        suffix = "加热" if kind == "heat" else "通风"
        self._attr_icon = "mdi:car-seat-heater" if kind == "heat" else "mdi:car-seat-cooler"
        self._attr_name = f"座椅{suffix}·{label}"
        self._attr_unique_id = f"{store['vin']}_seat_{kind}_{seat}"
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

    @property
    def available(self) -> bool:
        return self._link.available

    @property
    def current_option(self) -> str | None:
        lv = (self._link.seats.get(self._seat) or {}).get(self._kind)
        return LEVEL_BACK.get(lv)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "控制链路": self._link.last_via,
            "MQTT在线": self._link.available,
            "原始档位值": (self._link.seats.get(self._seat) or {}).get(self._kind),
        }

    async def async_select_option(self, option: str) -> None:
        level = LEVELS.get(option, "off")
        ok = await self._link.async_seat_set(self._seat, self._kind, level, dual=True)
        if not ok:
            # 两条链路都失败：回读一次真实状态（可能是车端拒绝）
            await self._link.async_poll_seats()
        self.async_write_ha_state()


# ==================== 座椅按摩（仅车机 MQTT，四座） ====================

MASSAGE_BODY_OFF = "关闭"
MASSAGE_MODE_NONE = "无"


class _MassageSelectBase(SelectEntity):
    """按摩实体的公共部分：监听链路、按座取部位表。"""

    _attr_has_entity_name = True

    def __init__(self, store: dict, seat: str, label: str):
        self._store = store
        self._link = store["link"]
        self._seat = seat
        self._label = label
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        self._unsub = self._link.add_listener(self._on_update)
        # 部位/模式表按座从车机拉取；拉不到时用 const 兜底表
        if self._link.available and not self._link.massage_tables.get(self._seat):
            self.hass.async_create_task(self._link.async_load_massage_tables())

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._link.available

    @property
    def _state(self) -> dict:
        return self._link.massage.get(self._seat) or {}

    @property
    def _bodies(self) -> list[dict]:
        return (
            (self._link.massage_tables.get(self._seat) or {}).get("bodies")
            or MASSAGE_BODIES_DEFAULT.get(self._seat)
            or []
        )

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "MQTT在线": self._link.available,
            "按摩开关": self._state.get("on"),
            "原始部位值": self._state.get("body"),
            "原始模式值": self._state.get("mode"),
            "原始力度值": self._state.get("strength"),
        }


class MassageBodySelect(_MassageSelectBase):
    """按摩部位。选「关闭」等价于关掉该座按摩（车端部位 off 即未运行）。"""

    _attr_icon = "mdi:seat-recline-extra"

    def __init__(self, store: dict, seat: str, label: str):
        super().__init__(store, seat, label)
        self._attr_name = f"座椅按摩部位·{label}"
        self._attr_unique_id = f"{store['vin']}_massage_body_{seat}"

    @property
    def options(self) -> list[str]:
        return [MASSAGE_BODY_OFF] + [b["name"] for b in self._bodies]

    @property
    def current_option(self) -> str | None:
        val = self._state.get("body")
        if not val or str(val).lower() == "off":
            return MASSAGE_BODY_OFF
        for b in self._bodies:
            if b["value"] == val:
                return b["name"]
        return None

    async def async_select_option(self, option: str) -> None:
        if option == MASSAGE_BODY_OFF:
            await self._link.async_massage_switch(self._seat, False)
        else:
            val = next((b["value"] for b in self._bodies if b["name"] == option), None)
            if val:
                await self._link.async_massage_body(self._seat, val)
        self.async_write_ha_state()


class MassageModeSelect(_MassageSelectBase):
    """按摩模式。可用模式随部位变化；副驾/二排左和「全身」部位无模式，只有「无」一项。"""

    _attr_icon = "mdi:vibrate"

    def __init__(self, store: dict, seat: str, label: str):
        super().__init__(store, seat, label)
        self._attr_name = f"座椅按摩模式·{label}"
        self._attr_unique_id = f"{store['vin']}_massage_mode_{seat}"

    @property
    def _modes(self) -> list[str]:
        body = self._state.get("body")
        for b in self._bodies:
            if b["value"] == body:
                return list(b.get("modes") or [])
        return []

    @property
    def options(self) -> list[str]:
        return [MASSAGE_MODE_NONE] + [MASSAGE_MODES.get(m, m) for m in self._modes]

    @property
    def current_option(self) -> str | None:
        val = self._state.get("mode")
        if not val:
            return MASSAGE_MODE_NONE
        return MASSAGE_MODES.get(val, val)

    async def async_select_option(self, option: str) -> None:
        if option == MASSAGE_MODE_NONE:
            self.async_write_ha_state()
            return
        val = next((m for m in self._modes if MASSAGE_MODES.get(m, m) == option), None)
        if val:
            await self._link.async_massage_mode(self._seat, val)
        self.async_write_ha_state()


class MassageStrengthSelect(_MassageSelectBase):
    """按摩力度：低/中/高（level_1 之类的写法车端会拒）。"""

    _attr_icon = "mdi:speedometer"

    def __init__(self, store: dict, seat: str, label: str):
        super().__init__(store, seat, label)
        self._attr_name = f"座椅按摩力度·{label}"
        self._attr_unique_id = f"{store['vin']}_massage_strength_{seat}"

    @property
    def _strengths(self) -> list[dict]:
        return (
            (self._link.massage_tables.get(self._seat) or {}).get("strengths")
            or MASSAGE_STRENGTHS_DEFAULT
        )

    @property
    def options(self) -> list[str]:
        return [s["name"] for s in self._strengths]

    @property
    def current_option(self) -> str | None:
        val = self._state.get("strength")
        if not val:
            return None
        for s in self._strengths:
            if s["value"] == val:
                return s["name"]
        return None

    async def async_select_option(self, option: str) -> None:
        val = next((s["value"] for s in self._strengths if s["name"] == option), None)
        if val:
            await self._link.async_massage_strength(self._seat, val)
        self.async_write_ha_state()
