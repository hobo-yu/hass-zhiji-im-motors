"""空调 climate 实体 — 左/右/后 三温区独立控制。

链路语义：
- 左（主驾）与右（副驾）共享前排压缩机，电源为整车空调开关（setACStatus），
  温度/风量/AUTO 按 position 独立（0 / 1）；
- 后排（pos=09）温度/风量独立，AUTO 即后排空调开关，走 acPowerStatus；
- MQTT 在线时全部走车机本地链路；车辆下电且 MQTT 断开时，
  主驾基础开关/设温/极速模式回落云端 RMT_AC；风量/风向仍仅支持 MQTT。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import AC_FAST_COOL_ON, AC_FAST_WARM_ON, DOMAIN
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)

TEMP_MIN = 16
TEMP_MAX = 30

FAN_FRONT = ["auto"] + [f"level_{i}" for i in range(1, 8)] + ["off"]
FAN_REAR = ["Auto"] + [str(i) for i in range(0, 8)]

# 车端风向枚举（aircondition 域 get/setWindDirection）→ 中文
WIND_NAME = {
    "face": "吹面",
    "foot": "吹脚",
    "face_foot": "面+脚",
    "foot_defrost": "脚+除霜",
    "defrost": "除霜",
    "face_foot_defrost": "面+脚+除霜",
    "face_defrost": "面+除霜",
    "auto": "自动",
}
WIND_VALUE = {v: k for k, v in WIND_NAME.items()}

OPTIMISTIC_TTL = 30  # 乐观状态有效期（秒）

ZONES = {
    "left": {
        "name": "空调·左（主驾）",
        "pos": "0",
        "dual": True,
        # 前排 AUTO(setAUTOStatus) 无真车实测样本，车端可能静默忽略；先移除该模式。
        "modes": [HVACMode.OFF, HVACMode.COOL],
    },
    "right": {
        "name": "空调·右（副驾）",
        "pos": "1",
        "dual": False,
        "modes": [HVACMode.OFF, HVACMode.COOL],
    },
    "rear": {
        "name": "空调·后排",
        "pos": "09",
        "dual": False,
        # 后排 AUTO 走 acPowerStatus，已真车实测，保留。
        "modes": [HVACMode.OFF, HVACMode.AUTO],
    },
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add: AddEntitiesCallback
) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        entities = [ZoneClimate(vstore, zone) for zone in ZONES]
        entities.append(FridgeClimate(vstore))
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
class ZoneClimate(CoordinatorEntity, ClimateEntity):
    _attr_has_entity_name = True
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = TEMP_MIN
    _attr_max_temp = TEMP_MAX
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, store: dict, zone: str):
        super().__init__(store["coordinator"])
        self._store = store
        self._zone = zone
        self._cfg = ZONES[zone]
        self._link = store.get("link")
        self._attr_name = self._cfg["name"]
        self._attr_unique_id = f"{store['vin']}_ac_{zone}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._attr_hvac_modes = list(self._cfg["modes"])
        self._attr_fan_modes = FAN_REAR if zone == "rear" else FAN_FRONT
        self._attr_supported_features |= ClimateEntityFeature.SWING_MODE
        if zone == "rear":
            # 2026-12-07 19:xx 真车实测：后排 setWindDirection pos=09 支持 face/foot/auto，
            # defrost 与组合档被车端拒绝（ret=1 other error），所以只给出这三档。
            self._attr_swing_modes = ["吹面", "吹脚", "自动"]
        else:
            # 前排 get/setWindDirection 共用 pos=0，八档全支持。
            self._attr_swing_modes = list(WIND_NAME.values())
        if zone == "left":
            self._attr_preset_modes = ["普通", "极速制冷", "极速加热"]
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE
        self._optimistic: dict[str, Any] = {}
        self._optimistic_ts = 0.0
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._link:
            self._unsub = self._link.add_listener(self._on_link_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _on_link_update(self) -> None:
        if self._optimistic and time.time() - self._optimistic_ts > OPTIMISTIC_TTL:
            self._optimistic.clear()
        self.async_write_ha_state()

    def _set_optimistic(self, **kv) -> None:
        self._optimistic.update(kv)
        self._optimistic_ts = time.time()

    # ---------- 数据源 ----------
    @property
    def _cloud_ac(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("ac") or {}

    @property
    def _cloud_period(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("period") or {}

    @property
    def _mqtt_on(self) -> bool:
        return bool(self._link and self._link.available)

    @property
    def _usage_mode(self) -> int | None:
        cat = (self.coordinator.data or {}).get("category") or {}
        basic = cat.get("basic") or {}
        value = basic.get("usgMd", cat.get("usgMd"))
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def _car_started(self) -> bool:
        return self._usage_mode == 3

    @property
    def _cloud_remote(self) -> bool:
        return bool(
            self._zone == "left"
            and self._link
            and self._link.cloud_ac_available
        )

    @property
    def _control_available(self) -> bool:
        return self._mqtt_on or self._cloud_remote

    @property
    def available(self) -> bool:
        if self._zone == "left":
            return self._mqtt_on or self._cloud_remote or bool(self._cloud_ac)
        return self._mqtt_on

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if self._mqtt_on:
            return self._attr_supported_features
        if self._cloud_remote:
            # 云端 RMT_AC 只覆盖主驾基础开关/设温/极速模式，不提供风量和风向。
            features = (
                ClimateEntityFeature.TARGET_TEMPERATURE
                | ClimateEntityFeature.TURN_ON
                | ClimateEntityFeature.TURN_OFF
            )
            if self._zone == "left":
                features |= ClimateEntityFeature.PRESET_MODE
            return features
        return ClimateEntityFeature(0)

    def _unavailable_reason(self) -> str | None:
        if self._control_available:
            return None
        if not self._mqtt_on and self._car_started:
            return "车辆已启动且 MQTT 断开：远程空调需在熄火状态使用"
        if not self._mqtt_on and self._usage_mode is None:
            return "车辆使用模式未知，暂时无法确认云端远程空调是否可用"
        if self._zone != "left":
            return "云端远程空调仅支持主驾温区；该温区需 MQTT 在线"
        return "MQTT 已断开，当前车辆状态不允许云端远程空调"

    def _require_control(self) -> None:
        if not self._control_available:
            raise HomeAssistantError(self._unavailable_reason() or "当前空调控制不可用")

    def _require_mqtt(self) -> None:
        if not self._mqtt_on:
            raise HomeAssistantError(
                "MQTT 已断开：风量、风向和后排空调控制只能通过车机本地链路执行。"
                "请让车机与 HA 恢复同一局域网连接后再操作。"
            )

    @property
    def hvac_mode(self) -> HVACMode:
        if "hvac" in self._optimistic:
            return HVACMode(self._optimistic["hvac"])
        if self._mqtt_on:
            st = self._link.ac.get(self._zone) or {}
            if self._zone == "rear":
                return HVACMode.AUTO if st.get("auto") else HVACMode.OFF
            if self._link.ac_power is False:
                return HVACMode.OFF
            # 前排不再暴露 AUTO：只按开机状态返回 COOL/OFF
            return HVACMode.COOL
        on = (self._cloud_ac.get("acOnOffDspCmd") or 0) == 1
        return HVACMode.COOL if on else HVACMode.OFF

    @property
    def current_temperature(self) -> float | None:
        return self._cloud_period.get("acInCarTemperature")

    @property
    def target_temperature(self) -> float | None:
        if "temp" in self._optimistic:
            return self._optimistic["temp"]
        if self._mqtt_on:
            t = (self._link.ac.get(self._zone) or {}).get("temp")
            if t is not None:
                return t
        if self._zone == "left":
            return self._cloud_ac.get("aclTemDspCmd")
        return None

    @property
    def fan_mode(self) -> str | None:
        if self._mqtt_on:
            return (self._link.ac.get(self._zone) or {}).get("fan")
        return None

    @property
    def swing_mode(self) -> str | None:
        if not self._mqtt_on:
            return None
        raw = (self._link.ac.get(self._zone) or {}).get("wind")
        if raw is None:
            return None
        return WIND_NAME.get(str(raw).lower(), str(raw))

    @property
    def preset_mode(self) -> str | None:
        if self._zone != "left":
            return None
        if "preset" in self._optimistic:
            return self._optimistic["preset"]
        if (self._cloud_ac.get("extremeTempControl") or 0) != 0:
            return "极速制冷"
        return "普通"

    @property
    def extra_state_attributes(self) -> dict:
        last = self._store.get("last_control") or {}
        attrs = {
            "控制链路": self._link.last_via if self._link else None,
            "MQTT在线": self._mqtt_on,
            "车辆使用模式": self._usage_mode,
            "控制可用": self._control_available,
            "当前控制链路": "MQTT" if self._mqtt_on else "云端远程" if self._cloud_remote else None,
            "不可用原因": self._unavailable_reason(),
            "最近指令": last.get("command"),
            "最近指令值": last.get("value"),
            "指令排队中": last.get("pending"),
            "温区位置码": self._cfg["pos"],
        }
        if self._zone == "left":
            attrs.update(
                {
                    "车端空调状态": self._cloud_ac.get("acStatus"),
                    "车外温度": self._cloud_period.get("outsideCarTemperature"),
                }
            )
        elif self._zone == "rear":
            raw = (self._link.ac.get("rear") or {}).get("wind") if self._mqtt_on else None
            attrs["风向"] = WIND_NAME.get(str(raw).lower(), raw) if raw else None
        return attrs

    # ---------- 控制 ----------
    async def async_set_temperature(self, **kwargs) -> None:
        self._require_control()
        temp = float(kwargs[ATTR_TEMPERATURE])
        temp = max(TEMP_MIN, min(TEMP_MAX, temp))
        if not self._link:
            raise HomeAssistantError("空调控制通道未初始化")

        if not self._mqtt_on:
            if not await self._link.async_ac_cloud_set_temperature(temp):
                raise HomeAssistantError("云端远程空调设温失败，请稍后重试")
            self._set_optimistic(temp=temp, hvac="cool")
            self.async_write_ha_state()
            return

        # 车端空调处于关闭时，单纯下发温度不会生效（也不会开机）；
        # 这里按 HA 常规语义：设温即视为要用空调，先开机再设温。
        was_auto = self.hvac_mode == HVACMode.AUTO
        if self.hvac_mode == HVACMode.OFF:
            if self._zone == "rear":
                if not await self._link.async_ac_set_auto("rear", True):
                    raise HomeAssistantError(
                        "后排空调开启失败：车端限制远程开启，请在车机上操作"
                    )
                was_auto = True
            elif not await self._link.async_ac_set_power(True, temp):
                raise HomeAssistantError("开启空调失败（MQTT 与云端均不可用）")

        ok = await self._link.async_ac_set_temperature(
            self._zone, temp, dual=self._cfg["dual"]
        )
        if not ok:
            raise HomeAssistantError("温度设置失败（MQTT 与云端均不可用）")
        self._set_optimistic(temp=temp, hvac="auto" if was_auto else "cool")
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._require_control()
        if not self._link:
            raise HomeAssistantError("空调控制通道未初始化")

        if not self._mqtt_on:
            if hvac_mode == HVACMode.OFF:
                ok = await self._link.async_ac_cloud_set_power(False)
            else:
                ok = await self._link.async_ac_cloud_set_power(
                    True, self.target_temperature or 24
                )
            if not ok:
                raise HomeAssistantError("云端远程空调开关失败，请稍后重试")
            self._set_optimistic(hvac="off" if hvac_mode == HVACMode.OFF else "cool")
            self.async_write_ha_state()
            return

        if hvac_mode == HVACMode.OFF:
            if self._zone == "rear":
                ok = await self._link.async_ac_set_auto("rear", False)
                if not ok:
                    raise HomeAssistantError(
                        "后排空调关闭失败：车机不在线或指令未应答"
                    )
            else:
                ok = await self._link.async_ac_set_power(False)
                if not ok:
                    raise HomeAssistantError("关闭空调失败（MQTT 与云端均不可用）")
            self._set_optimistic(hvac="off")
        elif hvac_mode == HVACMode.AUTO:
            # 仅后排支持 AUTO（acPowerStatus，已实测）；前排已移除该模式
            if self._zone != "rear":
                raise HomeAssistantError("前排空调不支持 AUTO 模式")
            ok = await self._link.async_ac_set_auto("rear", True)
            if not ok:
                raise HomeAssistantError("开启 AUTO 失败")
            self._set_optimistic(hvac="auto")
        else:  # COOL
            if self._link.ac_power is False:
                ok = await self._link.async_ac_set_power(True, self.target_temperature)
                if not ok:
                    raise HomeAssistantError("开启空调失败（MQTT 与云端均不可用）")
            # 前排不再发未实测的 setAUTOStatus；后排无 COOL 模式，不走到这里
            self._set_optimistic(hvac="cool")
        self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        self._require_mqtt()
        if not self._link:
            raise HomeAssistantError("MQTT 通道未初始化")
        ok = await self._link.async_ac_set_fan(self._zone, fan_mode)
        if not ok:
            raise HomeAssistantError("风量设置失败（MQTT 离线）")
        self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        self._require_mqtt()
        if not self._link:
            raise HomeAssistantError("MQTT 通道未初始化")
        value = WIND_VALUE.get(swing_mode, swing_mode)
        if self._zone == "rear" and value not in ("face", "foot", "auto"):
            raise HomeAssistantError(
                "后排风向只支持吹面 / 吹脚 / 自动（车端不支持其他档位）"
            )
        ok = await self._link.async_ac_set_wind(self._zone, value)
        if not ok:
            raise HomeAssistantError("风向设置失败（MQTT 离线或车端不支持）")
        self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._require_control()
        if self._zone != "left":
            return
        value = {
            "极速制冷": AC_FAST_COOL_ON,
            "极速加热": AC_FAST_WARM_ON,
        }.get(preset_mode)
        if not value:
            return
        if not await self._link.async_ac_cloud_send(value):
            raise HomeAssistantError("云端极速模式失败，请稍后重试")
        self._set_optimistic(preset=preset_mode)
        self.async_write_ha_state()


class FridgeClimate(CoordinatorEntity, ClimateEntity):
    """冰箱 climate（HA 无冰箱专用设备类，用温控卡片承载）。

    约束：远程控制冰箱要求车辆下电（usgMd≠3，车端限制）。
    commandValue = 开关(1开/2关):温度:时长h，时长由冰箱工作时长 number 实体控制。
    """

    _attr_has_entity_name = True
    _attr_name = "冰箱"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = -20
    _attr_max_temp = 50
    _attr_target_temperature_step = 1
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_unique_id = f"{store['vin']}_fridge_ac"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._optimistic: dict[str, Any] = {}

    @property
    def _fridge(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("fridge") or {}

    @property
    def _duration(self) -> float:
        return float(self._hass_data.get("fridge_duration") or 12.0)

    @property
    def _car_started(self) -> bool:
        basic = ((self.coordinator.data or {}).get("category") or {}).get("basic") or {}
        return basic.get("usgMd") == 3

    @property
    def supported_features(self) -> ClimateEntityFeature:
        return ClimateEntityFeature(0) if self._car_started else self._attr_supported_features

    def _require_power_off(self) -> None:
        if self._car_started:
            raise HomeAssistantError(
                "车辆已启动：远程冰箱控制要求车辆下电（车端限制）。"
                "请熄火后再操作。"
            )

    @property
    def hvac_mode(self) -> HVACMode:
        power = self._fridge.get("fridgePowerActrSts")
        real = HVACMode.COOL if power == 1 else HVACMode.OFF
        if "hvac" in self._optimistic:
            opt = HVACMode(self._optimistic["hvac"])
            # 车端已上报一致状态 → 清掉乐观值，恢复跟随车况
            if power is not None and opt == real:
                self._optimistic.pop("hvac", None)
            else:
                return opt
        return real

    @property
    def current_temperature(self) -> float | None:
        return self._fridge.get("fridgeActualTempActrSts")

    @property
    def target_temperature(self) -> float | None:
        real = self._fridge.get("fridgeSetTempActrSts")
        if "temp" in self._optimistic:
            opt = self._optimistic["temp"]
            if real is not None and float(real) == float(opt):
                self._optimistic.pop("temp", None)  # 车端已确认
            else:
                return opt
        return real

    @property
    def extra_state_attributes(self) -> dict:
        f = self._fridge
        last = self._hass_data.get("last_control") or {}
        return {
            "工作时长(小时)": self._duration,
            "控制可用": not self._car_started,
            "不可用原因": "车辆已启动，远程冰箱需下电" if self._car_started else None,
            "工作模式": f.get("fridgeModeActrSts"),
            "门状态": "开" if f.get("fridgeDoorOpenActrSts") == 1 else "关",
            "锁车后保温(小时)": f.get("hldFdgeAftLckTiSetInfo"),
            "最近指令结果": str((last.get("result") or {}).get("resultCode") or ""),
            "指令排队中": last.get("pending"),
        }

    def _value(self, on: bool, temp: int) -> str:
        return f"{1 if on else 2}:{temp}:{self._duration:.1f}"

    def _send(self, on: bool, temp: int, optimistic: dict):
        def _job():
            try:
                r = self._client.control(
                    self._vin,
                    "RMT_FRIDGE",
                    self._value(on, temp),
                    use_control3=True,
                    operate_device="ANDROID",
                )
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("冰箱指令失败: %s", e)
                self._optimistic.clear()
                self.schedule_update_ha_state()
                return
            self._hass_data["last_control"] = {
                "command": "RMT_FRIDGE",
                "value": self._value(on, temp),
                **r,
            }
            self.schedule_update_ha_state()

        self.hass.async_add_executor_job(_job)
        self._optimistic.update(optimistic)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._require_power_off()
        # 0 度是合法设定值，不能用 `or 8` 兜底；仅字段真正缺失时才用默认。
        current = self.target_temperature
        temp = int(current) if current is not None else 8
        if hvac_mode == HVACMode.OFF:
            self._send(False, temp, {"hvac": "off"})
        else:
            self._send(True, temp, {"hvac": "cool", "temp": temp})

    async def async_set_temperature(self, **kwargs) -> None:
        self._require_power_off()
        temp = int(kwargs[ATTR_TEMPERATURE])
        temp = max(-20, min(50, temp))
        on = self.hvac_mode != HVACMode.OFF
        optimistic: dict[str, Any] = {"temp": temp}
        if on:
            optimistic["hvac"] = "cool"
        self._send(on, temp, optimistic)

    @property
    def assumed_state(self) -> bool:
        return bool(self._optimistic)
