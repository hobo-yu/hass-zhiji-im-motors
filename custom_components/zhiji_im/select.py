"""select 平台：座椅加热/通风档位（MQTT 主 / 云端备）+ ESPHome 实体代理。"""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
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
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "select")


class SeatLevelSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_options = list(LEVELS.keys())
    _attr_icon = "mdi:car-seat-heater"

    def __init__(self, store: dict, seat: str, label: str, kind: str):
        self._store = store
        self._link = store["link"]
        self._seat = seat
        self._kind = kind
        suffix = "加热" if kind == "heat" else "通风"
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
