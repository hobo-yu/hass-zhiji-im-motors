"""light 平台：ESPHome 实体代理（充电口小门等外接模块）."""
from __future__ import annotations

from .proxy import add_proxies


async def async_setup_entry(hass, entry, async_add):
    add_proxies(hass.data["zhiji_im"][entry.entry_id], async_add, "light")
