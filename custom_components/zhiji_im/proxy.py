"""ESPHome 实体代理：把选中的 ESPHome 实体（如充电口小门控制器）挂到智己设备下.

原理：ESPHome 设备由 ESPHome 集成接入 HA，本集成不重复接入，
而是按用户在配置选项中选择的 entity_id 创建代理实体：
状态通过 async_track_state_change_event 实时跟随源实体；
操作（开关/按下/设定）通过调用源实体对应域的服务原路转发。
后期新增 ESPHome 模块后，在集成「选项」里追加选择即可（entry reload 生效）。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.cover import CoverEntity
from homeassistant.components.light import LightEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def get_vehicle_stores(store: dict) -> list[dict]:
    """返回该条目下所有车的 store（多车）；单车/旧条目回退为 [store]。

    多车架构：entry store 里 ``vehicles`` = {vin: vehicle_store}。所有平台 setup
    遍历本函数结果，为每辆车各建一套实体（unique_id/device identifier 已按 VIN 隔离）。
    """
    vehicles = store.get("vehicles") if isinstance(store, dict) else None
    if isinstance(vehicles, dict) and vehicles:
        return list(vehicles.values())
    return [store]

# 支持代理的域（顺序即配置选择器里的域过滤）
PROXY_DOMAINS = (
    "switch", "button", "sensor", "binary_sensor", "cover", "light", "select", "number",
)

_INVALID_STATES = ("unavailable", "unknown", "none", None)


def normalize_esphome_entities(value) -> dict[str, str]:
    """归一化 esphome_entities 存储：{src_entity_id: 别名}.

    兼容旧格式（entity_id 列表，别名空）；别名留空表示用源实体默认名。
    """
    if isinstance(value, dict):
        return {str(k): (str(v).strip() if v else "") for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return {str(k): "" for k in value}
    return {}


def proxy_unique_id(vin: str, src_entity_id: str) -> str:
    return f"{vin}_esp_{src_entity_id.replace('.', '_')}"


async def cleanup_removed_proxies(hass, entry) -> None:
    """清理已被取消选择的代理实体（注册表孤儿）."""
    from homeassistant.helpers import entity_registry as er

    vin = entry.data.get("vin") or ""
    keep = {
        proxy_unique_id(vin, src)
        for src in normalize_esphome_entities(entry.data.get("esphome_entities"))
    }
    reg = er.async_get(hass)
    prefix = f"{vin}_esp_"
    for ent in list(reg.entities.values()):
        if (
            ent.platform == DOMAIN
            and (ent.unique_id or "").startswith(prefix)
            and ent.unique_id not in keep
        ):
            _LOGGER.info("智己: 清理已取消选择的代理实体 %s", ent.entity_id)
            reg.async_remove(ent.entity_id)


def add_proxies(store: dict, async_add, domain: str) -> None:
    """平台 setup 钩子：为选中该域的 ESPHome 实体创建代理并注册."""
    srcs = store.get("esphome_entities") or {}
    entities = []
    for src in srcs:
        if src.split(".")[0] != domain:
            continue
        try:
            entities.append(_make_proxy(store, src, domain))
        except Exception:
            _LOGGER.exception("创建 ESPHome 代理失败: %s", src)
    if entities:
        async_add(entities)
        _LOGGER.info("智己: 挂载 %d 个 ESPHome 代理实体(%s)", len(entities), domain)


def _make_proxy(store: dict, src: str, domain: str) -> Entity:
    cls = {
        "sensor": EspSensorProxy,
        "binary_sensor": EspBinarySensorProxy,
        "switch": EspSwitchProxy,
        "button": EspButtonProxy,
        "cover": EspCoverProxy,
        "light": EspLightProxy,
        "select": EspSelectProxy,
        "number": EspNumberProxy,
    }[domain]
    return cls(store, src)


class EspProxyBase(Entity):
    """ESPHome 代理实体基类：状态监听 + 服务转发."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, store: dict, src: str):
        self._store = store
        self._src = src
        self._state: State | None = None
        hass: HomeAssistant = store["hass"]
        st = hass.states.get(src)
        # 名称：用户别名 > 源实体 friendly_name > entity_id 后缀
        # 启动竞态：源实体（ESPHome 异步连接）可能尚未出状态，
        # 此时先降级用 entity_id 后缀；源状态首次出现时再解析（见 async_added_to_hass）
        self._alias = ((store.get("esphome_entities") or {}).get(src) or "").strip()
        self._name_resolved = bool(self._alias) or st is not None
        self._attr_name = (
            self._alias
            or (st.attributes.get("friendly_name") if st else None)
            or src.split(".", 1)[1].replace("_", " ")
        )
        self._attr_unique_id = proxy_unique_id(store["vin"], src)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def extra_state_attributes(self) -> dict:
        return {"源实体": self._src, "数据来源": "ESPHome 实体代理"}

    @property
    def available(self) -> bool:
        # 仅源实体下线(unavailable)才代理不可用；源 unknown（在线未上报）保持可用，
        # 否则 HA 2026.4 会在 unavailable 状态下剥离 extra_state_attributes
        return self._state is not None and self._state.state != "unavailable"

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_event(event: Event) -> None:
            new_state = event.data.get("new_state")
            if new_state is not None:
                self._state = new_state
                self._maybe_resolve_name(new_state)
                self._sync_attrs()
            else:
                self._state = None  # 源实体被移除
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._src], _on_event)
        )
        st = self.hass.states.get(self._src)
        if st is not None:
            self._state = st
            self._maybe_resolve_name(st)
        self._sync_attrs()
        # 启动竞态下源状态可能稍后才出现，但先强制写入一次带属性的初始状态
        self.async_write_ha_state()

    def _sync_attrs(self) -> None:
        """钩子：随源状态同步 _attr_*（子类覆盖，避免覆盖 cached_property）。"""

    def _maybe_resolve_name(self, st: State) -> None:
        """无别名且尚未解析时，随源状态补齐 friendly_name（一次性）."""
        if self._name_resolved:
            return
        fn = st.attributes.get("friendly_name")
        if fn:
            self._attr_name = fn
            self._name_resolved = True

    async def _call(self, domain: str, service: str, data: dict | None = None) -> None:
        await self.hass.services.async_call(
            domain, service, {**(data or {}), "entity_id": self._src}, blocking=False
        )


class EspSensorProxy(EspProxyBase, SensorEntity):
    """传感器代理：值/单位/设备类跟随源实体（_attr 动态更新，勿覆盖 cached_property）."""

    _attr_device_class = None

    def _sync_attrs(self) -> None:
        st = self._state
        if st is None or st.state in _INVALID_STATES:
            self._attr_native_value = None
        else:
            self._attr_native_value = st.state
        self._attr_native_unit_of_measurement = (
            st.attributes.get("unit_of_measurement") if st else None
        )
        v = st.attributes.get("device_class") if st else None
        try:
            from homeassistant.components.sensor import SensorDeviceClass
            self._attr_device_class = SensorDeviceClass(v) if v else None
        except (ValueError, TypeError):
            self._attr_device_class = None


class EspBinarySensorProxy(EspProxyBase, BinarySensorEntity):
    """二值传感器代理.

    注意：device_class 在 HA 2026.4 是 cached_property（propcache），
    不能用 @property 覆盖（会导致实体状态写入异常），改用 _attr 动态更新。
    """

    _attr_device_class = None

    def _sync_attrs(self) -> None:
        """从源状态同步 _attr（device_class）."""
        v = self._state.attributes.get("device_class") if self._state else None
        try:
            from homeassistant.components.binary_sensor import BinarySensorDeviceClass
            self._attr_device_class = BinarySensorDeviceClass(v) if v else None
        except (ValueError, TypeError):
            self._attr_device_class = None

    @property
    def is_on(self) -> bool | None:
        if self._state is None or self._state.state in _INVALID_STATES:
            return None
        return self._state.state == "on"


class EspSwitchProxy(EspProxyBase, SwitchEntity):
    """开关代理."""

    @property
    def is_on(self) -> bool | None:
        if self._state is None or self._state.state in _INVALID_STATES:
            return None
        return self._state.state == "on"

    async def async_turn_on(self, **kwargs) -> None:
        await self._call("switch", "turn_on")

    async def async_turn_off(self, **kwargs) -> None:
        await self._call("switch", "turn_off")


class EspButtonProxy(EspProxyBase, ButtonEntity):
    """按钮代理."""

    async def async_press(self, **kwargs) -> None:
        await self._call("button", "press")


class EspCoverProxy(EspProxyBase, CoverEntity):
    """卷帘/舱门代理（充电口小门这类 cover 实体）."""

    _attr_is_closed = None
    _attr_current_cover_position = None

    def _sync_attrs(self) -> None:
        st = self._state
        if st is None or st.state in _INVALID_STATES:
            self._attr_is_closed = None
            self._attr_current_cover_position = None
        else:
            self._attr_is_closed = st.state == "closed"
            try:
                self._attr_current_cover_position = (
                    int(st.attributes.get("current_position"))
                    if st.attributes.get("current_position") is not None
                    else None
                )
            except (TypeError, ValueError):
                self._attr_current_cover_position = None

    @property
    def supported_features(self) -> int:
        v = self._state.attributes.get("supported_features") if self._state else 0
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    async def async_open_cover(self, **kwargs) -> None:
        await self._call("cover", "open_cover")

    async def async_close_cover(self, **kwargs) -> None:
        await self._call("cover", "close_cover")

    async def async_stop_cover(self, **kwargs) -> None:
        await self._call("cover", "stop_cover")


class EspLightProxy(EspProxyBase, LightEntity):
    """灯代理（透传亮度等参数）."""

    _attr_brightness = None

    def _sync_attrs(self) -> None:
        st = self._state
        try:
            self._attr_brightness = (
                int(st.attributes.get("brightness"))
                if st and st.attributes.get("brightness") is not None
                else None
            )
        except (TypeError, ValueError):
            self._attr_brightness = None

    @property
    def is_on(self) -> bool | None:
        if self._state is None or self._state.state in _INVALID_STATES:
            return None
        return self._state.state == "on"

    async def async_turn_on(self, **kwargs) -> None:
        data = {k: v for k, v in kwargs.items() if v is not None and k != "transition"}
        if "transition" in kwargs and kwargs["transition"] is not None:
            data["transition"] = kwargs["transition"]
        await self._call("light", "turn_on", data or None)

    async def async_turn_off(self, **kwargs) -> None:
        await self._call("light", "turn_off")


class EspSelectProxy(EspProxyBase, SelectEntity):
    """选项代理."""

    _attr_current_option = None
    _attr_options = []

    def _sync_attrs(self) -> None:
        st = self._state
        if st is None or st.state in _INVALID_STATES:
            self._attr_current_option = None
        else:
            self._attr_current_option = st.state
        self._attr_options = (st.attributes.get("options") or []) if st else []

    async def async_select_option(self, option: str) -> None:
        await self._call("select", "select_option", {"option": option})


class EspNumberProxy(EspProxyBase, NumberEntity):
    """数值代理."""

    _attr_native_value = None

    def _sync_attrs(self) -> None:
        st = self._state
        if st is None or st.state in _INVALID_STATES:
            self._attr_native_value = None
        else:
            try:
                self._attr_native_value = float(st.state)
            except (TypeError, ValueError):
                self._attr_native_value = None
        a = st.attributes if st else {}
        self._attr_native_min_value = a.get("min")
        self._attr_native_max_value = a.get("max")
        self._attr_native_step = a.get("step")
        self._attr_native_unit_of_measurement = a.get("unit_of_measurement")

    async def async_set_native_value(self, value: float) -> None:
        await self._call("number", "set_value", {"value": value})
