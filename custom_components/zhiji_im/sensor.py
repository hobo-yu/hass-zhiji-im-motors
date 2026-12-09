"""传感器：电量/续航/温度/里程统计/冰箱/在线状态等."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .proxy import add_proxies, get_vehicle_stores
from .const import (
    BMS_ACTIVE_CHARGE_STATES, BMS_CHARGE_STATUS_LABELS, DOMAIN,
    OTA_STATUS_PENDING, OTA_STATUS_PROCESSING, USG_MD_LABELS
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        sensors = [
            ZhijiSensor(vstore, "电量", "bmsPackSOCDsp", PERCENTAGE, SensorDeviceClass.BATTERY, icon="mdi:current-dc", state_class=SensorStateClass.MEASUREMENT),
            ZhijiSensor(vstore, "纯电续航", "cltcVehElecRng", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE),
            ZhijiSensor(vstore, "综合续航", "icbVehElecRng", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE),
            ZhijiSensor(vstore, "燃油续航", "icbVehFuelRng", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE),
            ZhijiSensor(vstore, "车内温度", "acInCarTemperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
            ZhijiSensor(vstore, "车外温度", "outsideCarTemperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
            ZhijiSensor(vstore, "冰箱设定温度", "fridgeSetTempActrSts", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
            ZhijiSensor(vstore, "冰箱实际温度", "fridgeActualTempActrSts", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
            ZhijiSensor(vstore, "冰箱开关状态", "fridgePowerActrSts", None, None, icon="mdi:fridge", value_map={1: "开", 2: "关"}),
            ZhijiSensor(vstore, "车速", "vehSpeed", "km/h", SensorDeviceClass.SPEED, state_class=SensorStateClass.MEASUREMENT),
            ZhijiSensor(vstore, "使用模式", "usgMd", None, None, icon="mdi:car", value_map=USG_MD_LABELS),
            VehicleOnlineSensor(vstore),
            IMDataFreshnessSensor(vstore),
            ZhijiSensor(vstore, "总里程", "totalMileage", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, state_class=SensorStateClass.TOTAL_INCREASING),
            ZhijiSensor(vstore, "IM AD累计里程", "imadTotalMileage", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, state_class=SensorStateClass.TOTAL_INCREASING),
            ZhijiSensor(vstore, "IM AD累计时长(分)", "imadMileageDuration", None, None, icon="mdi:robot", state_class=SensorStateClass.TOTAL_INCREASING),
            ZhijiSensor(vstore, "IM AD使用率", "imadPercentage", PERCENTAGE, None, icon="mdi:robot", state_class=SensorStateClass.MEASUREMENT),
            ZhijiSensor(vstore, "陪伴天数", "activeDays", None, None, icon="mdi:heart", state_class=SensorStateClass.TOTAL_INCREASING),
            ZhijiSensor(vstore, "纯电里程占比", "electricPercentage", PERCENTAGE, None, state_class=SensorStateClass.MEASUREMENT),
            JourneySensor(vstore),
            ZhijiSensor(vstore, "电池电压", "bmsPackVol", UnitOfElectricPotential.VOLT, SensorDeviceClass.VOLTAGE, icon="mdi:current-dc", state_class=SensorStateClass.MEASUREMENT),
            ZhijiSensor(vstore, "电池电流", "bmsPackCrnt", UnitOfElectricCurrent.AMPERE, SensorDeviceClass.CURRENT, icon="mdi:current-dc", state_class=SensorStateClass.MEASUREMENT),
            ChargePowerSensor(vstore),
            OfficialPowerSensor(vstore),
            ChargeStatusCodeSensor(vstore),
            ChargeRemainTimeSensor(vstore),
            ChargeStatusSensor(vstore),
            ZhijiSensor(vstore, "充电限值", "imcuChrgTrgtSOCDspCmd", PERCENTAGE, None, icon="mdi:current-ac", state_class=SensorStateClass.MEASUREMENT),
            ZhijiSensor(vstore, "预约充电开关", "imcuReserCtrlDspCmd", None, None, icon="mdi:clock-check-outline", value_map={1: "开", 2: "关"}),
            # 天气/位置名称：v6 车况 data.weatherInfo（云端随车辆位置生成，官方/手表 App 同源）
            WeatherCitySensor(vstore),
            WeatherConditionSensor(vstore),
            WeatherTemperatureSensor(vstore),
            ZhijiSensor(vstore, "水晶", "points", "颗", None, icon="mdi:diamond-stone"),
            StoneSensor(vstore),
            ZhijiSensor(vstore, "累计签到天数", "signDays", "天", None, icon="mdi:calendar-check", state_class=SensorStateClass.TOTAL_INCREASING),
            OTASensor(vstore),
            OTAProgressSensor(vstore),
            NavigationSensor(vstore),
            NavigationMetricSensor(vstore, "distance"),
            NavigationMetricSensor(vstore, "time"),
            NavigationMetricSensor(vstore, "progress"),
            AccelSensor(vstore, "x"),
            AccelSensor(vstore, "y"),
            VehicleVolumeSensor(vstore),
            LyricSensor(vstore),
        ]
        sensors += [
            BookingTimeSensor(vstore, "预约充电时段", start=True),
            BookingTimeSensor(vstore, "预约充电结束", start=False),
            # 胎压/胎温：慢速通道缺数据时保留快速通道最后状态
            RetainSensor(vstore, "左前胎压", "frontLeftTirePressure", UnitOfPressure.KPA, SensorDeviceClass.PRESSURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "右前胎压", "frontRightTirePressure", UnitOfPressure.KPA, SensorDeviceClass.PRESSURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "左后胎压", "rearLeftTirePressure", UnitOfPressure.KPA, SensorDeviceClass.PRESSURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "右后胎压", "rearRightTirePressure", UnitOfPressure.KPA, SensorDeviceClass.PRESSURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "左前胎温", "flTireTem", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "右前胎温", "frTireTem", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "左后胎温", "rlTireTem", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "右后胎温", "rrTireTem", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, state_class=SensorStateClass.MEASUREMENT),
            # 车窗开度：快速通道精确 0~1 → %，慢速通道 wndOpenSts 备用，再兜底缓存
            WindowPositionSensor(vstore, "左前车窗", "frontLeft", "fl"),
            WindowPositionSensor(vstore, "右前车窗", "frontRight", "fr"),
            WindowPositionSensor(vstore, "左后车窗", "rearLeft", "rl"),
            WindowPositionSensor(vstore, "右后车窗", "rearRight", "rr"),
            # 直流快充（OfbdChrgr=off-board charger，直流充电桩输出；不是 V2L 放电）
            RetainSensor(vstore, "直流快充输出电压", "bmsOfbdChrgrOtptVol", UnitOfElectricPotential.VOLT, SensorDeviceClass.VOLTAGE, icon="mdi:current-dc", state_class=SensorStateClass.MEASUREMENT),
            RetainSensor(vstore, "直流快充输出电流", "bmsOfbdChrgrOtptCrnt", UnitOfElectricCurrent.AMPERE, SensorDeviceClass.CURRENT, icon="mdi:current-dc", state_class=SensorStateClass.MEASUREMENT),
            DCFastChargePowerSensor(vstore),
        ]
        async_add(sensors)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "sensor")


def _charge_status(data: dict) -> int | None:
    """读取 hvBattery.bmsChargeStatus，兼容 period 旧字段。"""
    cat = data or {}
    v = ((cat.get("category") or {}).get("hvBattery") or {}).get("bmsChargeStatus")
    if v is None:
        v = (cat.get("category") or {}).get("period", {}).get("bmsChargeStatus")
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _dc_charge_power(period: dict) -> float | None:
    """直流充电桩输出功率（kW）= 输出电压 × 输出电流。"""
    try:
        vol = period.get("bmsOfbdChrgrOtptVol")
        crnt = period.get("bmsOfbdChrgrOtptCrnt")
        if vol is None or crnt is None:
            return None
        return round(abs(float(vol) * float(crnt)) / 1000, 2)
    except (TypeError, ValueError):
        return None


def _dig(data: dict, field: str) -> Any:
    """按字段名在 category / mileage 各区块中查找."""
    if not data:
        return None
    cat = data.get("category") or {}
    if field in cat:
        return cat.get(field)
    for block in cat.values():
        if isinstance(block, dict) and field in block:
            return block.get(field)
    top = data.get("top") or {}
    if isinstance(top, dict) and field in top:
        return top.get(field)
    mileage = data.get("mileage") or {}
    if field in mileage:
        return mileage.get(field)
    home = data.get("home_info") or {}
    if field in home:
        return home.get(field)
    stone = data.get("stone") or {}
    if field in stone:
        return stone.get(field)
    return None


ONLINE_GRACE_MIN = 15      # 断联宽限期（分钟）：车机/T-Box 正常休眠在此窗口内不判离线


class _OnlineExtra(ExtraStoredData):
    """持久化“最后在线时间”，避免 HA 重启后宽限期从零开始。"""

    def __init__(self, last_seen: float | None):
        self.last_seen = last_seen

    def as_dict(self) -> dict[str, Any]:
        return {"last_seen": self.last_seen}

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> "_OnlineExtra | None":
        if not isinstance(restored, dict):
            return None
        return cls(restored.get("last_seen"))


class VehicleOnlineSensor(RestoreEntity, SensorEntity):
    """车辆在线状态（带断联宽限期，替代直接映射 isOnLine 的 0/1）。

    在线证据（任一成立即刷新“最后在线时间”）：
    1. 云端 isOnLine=1 —— T-Box 与智己服务器握手正常；
    2. 局域网 MQTT 链路在线 —— 车和 HA 在同一网络，最直接的铁证；
    3. 实时推送通道已连接 —— 代码里按“车况活跃”启停。

    注意：不能把“车况接口取数成功”当作在线证据 —— 车离线时云端仍会返回
    最后一次缓存的车况且 HTTP 200，那样会导致永远不判离线。

    三条证据全部消失后进入宽限期（默认 15 分钟，options.offline_grace_min 可调）：
    宽限期内为「休眠」—— 车机/T-Box 正常休眠、地库弱信号、隧道断网都算正常；
    超过宽限期才判「离线」。
    """

    _attr_has_entity_name = True
    _attr_name = "在线状态"
    _attr_icon = "mdi:wifi"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, store: dict):
        self._store = store
        self._coordinator = store["coordinator"]
        self._attr_unique_id = f"{store['vin']}_isOnLine"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._last_seen: float | None = None
        self._via = "-"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        try:
            extra = await self.async_get_last_extra_data()
        except Exception:  # noqa: BLE001
            extra = None
        if extra is not None:
            try:
                val = extra.as_dict().get("last_seen")
                if val:
                    self._last_seen = float(val)
            except (TypeError, ValueError):
                pass
        if self._last_seen is None:
            # 首次运行/无历史：把启动时刻当作最后在线，避免一上来就报“离线”
            self._last_seen = time.time()

    @property
    def extra_restore_state_data(self) -> _OnlineExtra:
        return _OnlineExtra(self._last_seen)

    @property
    def _grace_sec(self) -> int:
        try:
            minutes = float(
                (self._store.get("entry").options or {}).get(
                    "offline_grace_min", ONLINE_GRACE_MIN
                )
            )
        except (AttributeError, TypeError, ValueError):
            minutes = ONLINE_GRACE_MIN
        return max(1, int(minutes * 60))

    def _evidence(self) -> tuple[bool, str]:
        data = self._coordinator.data or {}
        online = _dig(data, "isOnLine")
        if str(online) == "1":
            return True, "云端握手"
        link = self._store.get("link")
        if link is not None and getattr(link, "available", False):
            return True, "局域网 MQTT"
        push = self._store.get("push")
        if push is not None and getattr(push, "connected", False):
            return True, "实时推送"
        return False, "云端标记=" + (str(online) if online is not None else "无数据")

    @property
    def native_value(self):
        alive, via = self._evidence()
        now = time.time()
        if alive:
            self._last_seen = now
            self._via = via
            return "在线"
        if self._last_seen and now - self._last_seen <= self._grace_sec:
            self._via = f"无证据（{via}），宽限中"
            return "休眠"
        self._via = via
        return "离线"

    @property
    def extra_state_attributes(self) -> dict:
        data = self._coordinator.data or {}
        now = time.time()
        attrs: dict[str, Any] = {
            "云端在线标记": _dig(data, "isOnLine"),
            "判定依据": self._via,
            "断联宽限期": f"{self._grace_sec // 60} 分钟",
            "数据状态": "缓存托底" if data.get("im_data_stale") else "实时",
            "是否在线": self.native_value == "在线",
        }
        if self._last_seen:
            attrs["最后在线时间"] = datetime.fromtimestamp(self._last_seen).isoformat(
                timespec="seconds"
            )
            idle = int((now - self._last_seen) / 60)
            attrs["已断联"] = f"{idle} 分钟"
        else:
            attrs["最后在线时间"] = None
            attrs["已断联"] = "未知（尚无在线记录）"
        link = self._store.get("link")
        attrs["局域网 MQTT"] = "在线" if link is not None and link.available else "离线"
        return attrs

    @property
    def available(self) -> bool:
        return self._coordinator.last_update_success


class ZhijiSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        store: dict,
        name: str,
        field: str,
        unit: str | None,
        device_class: SensorDeviceClass | None,
        icon: str | None = None,
        state_class: SensorStateClass | None = None,
        value_map: dict | None = None,
        entity_category: EntityCategory | None = None,
    ):
        super().__init__(store["coordinator"])
        self._field = field
        self._value_map = value_map or {}
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_{field}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_icon = icon
        self._attr_entity_category = entity_category
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._store = store

    @property
    def native_value(self):
        v = _dig(self.coordinator.data, self._field)
        if v is None:
            return None
        if self._value_map:
            try:
                return self._value_map.get(int(v), v)
            except (ValueError, TypeError):
                return v
        return v

    @property
    def extra_state_attributes(self) -> dict:
        # 数据新鲜度：取数偶发失败时协调器会沿用上次成功快照，
        # 这里让每个车况传感器都能标注是否走缓存、上次成功时间。
        data = self.coordinator.data or {}
        attrs = {}
        if data.get("im_data_stale"):
            attrs["数据状态"] = "缓存托底"
            if data.get("im_data_stale_reason"):
                attrs["托底原因"] = data["im_data_stale_reason"]
            if data.get("im_data_stale_count"):
                attrs["连续失败轮次"] = data["im_data_stale_count"]
        if data.get("im_last_success"):
            attrs["最近IM数据时间"] = data["im_last_success"]
        return attrs


class IMDataFreshnessSensor(CoordinatorEntity, SensorEntity):
    """最近一次成功从 IM 云端拿到车况的时间戳。

    每次取数成功都会更新 -> history 里持续有记录点，可画数据到达曲线，
    一眼区分「真离线」与「通信抖动」：真离线是云端 isOnLine=0；
    通信抖动时由协调器缓存托底，本实体时间停在上次成功点、属性标注托底。
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:cloud-check-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "最近IM数据时间"
        self._attr_unique_id = f"{store['vin']}_im_data_freshness"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self):
        ts = (self.coordinator.data or {}).get("im_last_success")
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts)
        except (ValueError, TypeError):
            return None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        attrs = {
            "数据状态": "缓存托底" if data.get("im_data_stale") else "实时",
        }
        for key, label in (
            ("im_data_stale_since", "托底起始"),
            ("im_data_stale_reason", "托底原因"),
            ("im_data_stale_count", "连续失败轮次"),
        ):
            if data.get(key) is not None:
                attrs[label] = data[key]
        online = _dig(data, "isOnLine")
        if online is not None:
            attrs["云端在线状态"] = "在线" if str(online) == "1" else "离线"
        return attrs

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class _WeatherSensorBase(CoordinatorEntity, SensorEntity):
    """车辆所在地天气/位置名称基类：v6 车况 data.weatherInfo。

    天气按车辆位置实时生成（城市区名/天气现象/温度/图标）。
    位置名称优先取 watch 车况 period.position，天气本身仍取 v6 weatherInfo。
    """

    _attr_has_entity_name = True

    # weatherCodeEnum → HA 图标（未匹配时用通用天气图标）
    _CODE_ICONS = {
        "ICONSUNNY": "mdi:weather-sunny", "ICONSUNDAY": "mdi:weather-sunny",
        "ICONCLOUDY": "mdi:weather-cloudy", "ICONPARTLYCLOUDY": "mdi:weather-partly-cloudy",
        "ICONFOG": "mdi:weather-fog", "ICONHAZE": "mdi:weather-fog",
        "ICONRAIN": "mdi:weather-rainy", "ICONLIGHTRAIN": "mdi:weather-pouring",
        "ICONSHOWER": "mdi:weather-pouring", "ICONHEAVYRAIN": "mdi:weather-pouring",
        "ICONSNOW": "mdi:weather-snowy", "ICONSNOWSHOWER": "mdi:weather-snowy-heavy",
        "ICONTHUNDERSHOWER": "mdi:weather-lightning-rainy",
        "ICONWINDY": "mdi:weather-windy", "ICONTORNADO": "mdi:weather-tornado",
        "ICONDUST": "mdi:weather-dust",
    }

    def __init__(self, store: dict, name: str, key: str):
        super().__init__(store["coordinator"])
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_weather_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._store = store

    def _weather(self) -> dict:
        return (self.coordinator.data or {}).get("weatherInfo") or {}

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class WeatherCitySensor(_WeatherSensorBase):
    """所在位置：优先云端 watch 的 period.position（道路/地点名）。

    watch 未返回位置名称时，回落到 v6 weatherInfo.city，避免实体变 unknown。
    """

    _attr_icon = "mdi:map-marker"

    def __init__(self, store: dict):
        super().__init__(store, "所在位置", "city")

    def _cloud_position(self) -> str | None:
        cat = (self.coordinator.data or {}).get("category") or {}
        value = (cat.get("period") or {}).get("position")
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    @property
    def native_value(self) -> str | None:
        return self._cloud_position() or self._weather().get("city")

    @property
    def extra_state_attributes(self) -> dict:
        cloud = self._cloud_position()
        return {
            "数据来源": "watch 车况 period.position" if cloud else "v6 车况 weatherInfo.city（回落）",
            "云端位置名称": cloud,
            "天气位置名称": self._weather().get("city"),
        }


class WeatherConditionSensor(_WeatherSensorBase):
    """所在天气现象（晴/雾/雨…），属性带云端图标."""

    def __init__(self, store: dict):
        super().__init__(store, "所在天气", "condition")

    @property
    def native_value(self) -> str | None:
        return self._weather().get("condition")

    @property
    def icon(self) -> str:
        code = self._weather().get("weatherCodeEnum") or ""
        return self._CODE_ICONS.get(code.upper(), "mdi:weather-cloudy")

    @property
    def extra_state_attributes(self) -> dict:
        w = self._weather()
        return {
            "weather_code": w.get("weatherCodeEnum"),
            "云端图标": w.get("iconUrl"),
        }


class WeatherTemperatureSensor(_WeatherSensorBase):
    """所在气温（℃）."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store, "所在气温", "temperature")

    @property
    def native_value(self):
        v = self._weather().get("temperature")
        try:
            return float(v) if v is not None and v != "" else None
        except (TypeError, ValueError):
            return None


class RetainSensor(ZhijiSensor):
    """带最后状态保留的传感器：当前数据缺字段时返回上一次的非 None 值。

    场景：熄火后 TBox 深睡，慢速轮询的 period 区块可能变空，
    此时保留快速推送通道（行驶/充电中每 2s）最后一次上报的数值。
    """

    def __init__(self, store: dict, *args, **kwargs):
        super().__init__(store, *args, **kwargs)
        store.setdefault("retain_cache", {})
        store.setdefault("retain_cache_ts", {})

    @property
    def native_value(self):
        v = _dig(self.coordinator.data, self._field)
        if v is not None:
            if self._value_map:
                try:
                    v = self._value_map.get(int(v), v)
                except (ValueError, TypeError):
                    pass
            self._store["retain_cache"][self._field] = v
            self._store["retain_cache_ts"][self._field] = datetime.now()
            return v
        return self._store["retain_cache"].get(self._field)

    @property
    def extra_state_attributes(self):
        ts = self._store["retain_cache_ts"].get(self._field)
        return {"最后上报时间": ts.isoformat() if ts else None}


class WindowPositionSensor(CoordinatorEntity, SensorEntity):
    """车窗开度（%）。

    取值优先级：快速通道 period.{pos}WindowPosition（0~1 精确开度）
    → 慢速通道 window.{short}WndOpenSts（0/1 开关状态备用）
    → 保留最后缓存值（熄火深睡时两个通道都可能缺数据）。
    """

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:window-open"

    def __init__(self, store: dict, name: str, pos: str, short: str):
        super().__init__(store["coordinator"])
        self._pos = pos
        self._short = short
        self._store = store
        store.setdefault("retain_cache", {})
        store.setdefault("retain_cache_ts", {})
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_window_{pos}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    def _cat(self, block: str) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get(block) or {}

    @property
    def native_value(self) -> float | None:
        # 1) 快速通道精确开度（实测刻度为百分比 0~100，通风位≈12.5%；兼容 0~1 小数）
        v = self._cat("period").get(f"{self._pos}WindowPosition")
        try:
            if v is not None:
                x = float(v)
                pct = round(x * 100.0, 1) if 0 < x <= 1.0 else round(x, 1)
                self._store["retain_cache"][f"win_{self._pos}"] = pct
                self._store["retain_cache_ts"][f"win_{self._pos}"] = datetime.now()
                return pct
        except (TypeError, ValueError):
            pass
        # 2) 慢速通道备用：只信「关」信号（0→0%）；「开」不等于 100%，
        #    此时保留快速通道最后上报的精确百分比
        st = self._cat("window").get(f"{self._short}WndOpenSts")
        if st is not None:
            try:
                if int(st) == 0:
                    self._store["retain_cache"][f"win_{self._pos}"] = 0.0
                    self._store["retain_cache_ts"][f"win_{self._pos}"] = datetime.now()
                    return 0.0
            except (TypeError, ValueError):
                pass
        # 3) 保留快速通道最后缓存（慢速「开」或两通道都缺数据时）
        return self._store["retain_cache"].get(f"win_{self._pos}")

    @property
    def extra_state_attributes(self):
        ts = self._store["retain_cache_ts"].get(f"win_{self._pos}")
        # 标明当前数据来源
        if self._cat("period").get(f"{self._pos}WindowPosition") is not None:
            src = "精确开度"
        elif self._cat("window").get(f"{self._short}WndOpenSts") == 0:
            src = "关闭信号（慢速通道）"
        else:
            src = "保留快速通道最后百分比"
        return {"数据来源": src, "最后上报时间": ts.isoformat() if ts else None}

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class StoneSensor(CoordinatorEntity, SensorEntity):
    """原石余额（planet csop 两步加密链路，30 分钟节流）。

    托底：coordinator 每轮重建 data，原石 30min 才刷新一次 → 数据层会把上次
    成功值回填；这里再加实例级 retain，极端情况（首轮即失败）也不至于变 unknown。
    属性标注数据是否本轮刷新及缓存时间，避免把旧值误当实时。
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:diamond"
    _attr_native_unit_of_measurement = "颗"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "原石"
        self._attr_unique_id = f"{store['vin']}_stone"
        self._store = store
        store.setdefault("stone_retain", {})
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self) -> float | None:
        val = _dig(self.coordinator.data, "count")
        if val is None:
            val = self._store["stone_retain"].get("count")
        try:
            out = float(val) if val is not None else None
        except (TypeError, ValueError):
            out = None
        if out is not None:
            self._store["stone_retain"]["count"] = out
        return out

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        stone = data.get("stone") or self._store["stone_retain"] or {}
        # 同步明细到实例缓存，供无数据轮次兜底
        for k in ("total", "txTotal", "lastTxType", "lastTxTime", "lastTxValue"):
            if stone.get(k) is not None:
                self._store["stone_retain"][k] = stone[k]
        attrs = {}
        if stone.get("total") is not None:
            attrs["原石总数"] = stone["total"]
        if stone.get("txTotal") is not None:
            attrs["明细笔数"] = stone["txTotal"]
        if stone.get("lastTxType"):
            attrs["最近一笔"] = f"{stone.get('lastTxTime')} {stone.get('lastTxType')} +{stone.get('lastTxValue')}"
        fresh = data.get("stone_fresh")
        if fresh is True:
            attrs["数据状态"] = "本轮刷新"
        elif fresh is False:
            attrs["数据状态"] = "缓存(30min节流)"
        ts = data.get("stone_cache_ts")
        if ts is not None:
            attrs["数据时间"] = ts.isoformat(timespec="seconds")
        return attrs

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class JourneySensor(CoordinatorEntity, SensorEntity):
    """今日行程里程 + 行程/能耗全览属性（官方 App 行程页同源数据）。

    state 用独立数值便于 recorder 画曲线；大块 JSON 放属性供 Web 页直接读取。
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:map-marker-path"
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "今日行程里程"
        self._attr_unique_id = f"{store['vin']}_journey_overview"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._store = store
        store.setdefault("journey_retain", {})

    def _journey(self) -> dict:
        j = (self.coordinator.data or {}).get("journey") or {}
        if j:
            self._store["journey_retain"].update(j)
        return j or self._store["journey_retain"]

    @property
    def native_value(self):
        j = self._journey()
        try:
            return float((j.get("today") or {}).get("dayMileage"))
        except (TypeError, ValueError, AttributeError):
            return None

    @property
    def extra_state_attributes(self) -> dict:
        j = self._journey()
        return {
            "total_mileage": j.get("totalMileage"),
            "imad_total_mileage": j.get("imadTotalMileage"),
            "active_days": j.get("activeDays"),
            "has_trip_dates": j.get("hasTripDates") or [],
            "today": j.get("today") or {},
            "recent_energy_days": j.get("recentEnergyDays") or [],
            "recent_7_days": j.get("recent7NaturalDays") or [],
            "monthly6": j.get("monthly6") or [],
            "trips_by_date": j.get("tripsByDate") or {},
            "energy_average": j.get("energyAverage"),
            "updated_at": j.get("updatedAt"),
        }


class ChargeStatusSensor(ZhijiSensor):
    """充电状态（文字标签）+ 原始数值属性。

    HA 的 extra_state_attributes 会随每次 state 变化存入 recorder（历史详情里能看到），
    但不能画曲线、不进长期统计；因此原始状态码另做 ChargeStatusCodeSensor 独立实体。
    """

    def __init__(self, store: dict):
        super().__init__(
            store, "充电状态", "bmsChargeStatus", None, None,
            icon="mdi:current-ac", value_map=BMS_CHARGE_STATUS_LABELS,
        )

    @property
    def extra_state_attributes(self) -> dict:
        cat = (self.coordinator.data or {}).get("category") or {}
        hb = cat.get("hvBattery") or {}
        per = cat.get("period") or {}
        c, v = per.get("bmsPackCrnt"), per.get("bmsPackVol")
        try:
            calc = round(float(c) * float(v) / 1000, 3) if c is not None and v is not None else None
        except (TypeError, ValueError):
            calc = None
        return {
            "原始状态码": hb.get("bmsChargeStatus"),
            "停止原因原始码": hb.get("bmsChrgSpRsn"),
            "停止原因说明": "智己云端原始码；尚未确认与 GB/T 27930 CST 的映射，不按国标猜测",
            "电池电压(V)": v,
            "电池电流(A)": c,
            "计算功率(kW)": calc,
            "官方功率(kW)": per.get("power"),
            "剩余充电时间(分)": per.get("chargingRemainTime"),
            "充电桩输出电压(V)": per.get("bmsOfbdChrgrOtptVol"),
            "充电桩输出电流(A)": per.get("bmsOfbdChrgrOtptCrnt"),
            "充电桩功率(kW)": _dc_charge_power(per),
            "快充标记(原始值)": per.get("fastCharge"),
            "数据来源": "GET /api/vus/v6/tab/vehicle (+watch 兜底)",
        }


class ChargeStatusCodeSensor(CoordinatorEntity, SensorEntity):
    """充电状态原始码（含 10=快充中），数值实体，可被 recorder 记录并画历史曲线。"""

    _attr_has_entity_name = True
    _attr_icon = "mdi:numeric"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "充电状态码"
        self._attr_unique_id = f"{store['vin']}_bms_charge_status_code"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self):
        hb = ((self.coordinator.data or {}).get("category") or {}).get("hvBattery") or {}
        v = hb.get("bmsChargeStatus")
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict:
        v = self.native_value
        return {"状态含义": BMS_CHARGE_STATUS_LABELS.get(v, "未知")}

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class OfficialPowerSensor(CoordinatorEntity, SensorEntity):
    """官方 period.power 原始功率（kW，无符号绝对值）；独立数值实体可画历史曲线，
    与自算的带符号「电池功率」对照。"""

    _attr_has_entity_name = True
    _attr_icon = "mdi:current-dc"
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "官方电池功率"
        self._attr_unique_id = f"{store['vin']}_official_power"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self):
        per = ((self.coordinator.data or {}).get("category") or {}).get("period") or {}
        v = per.get("power")
        try:
            return round(float(v), 3) if v is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class ChargePowerSensor(CoordinatorEntity, SensorEntity):
    """电池功率（带方向，kW）= bmsPackCrnt × bmsPackVol / 1000。
    负=充电（电流为负），正=放电/哨兵耗电（电流为正）。
    2026-12-01 校正：官方 period.power 是不带符号的绝对值，且部分时段（静置/哨兵）
    端点不下发（unknown）；改用电流×电压自算，既带符号又能全程托底。official power 放属性里对照。
    状态 3 = 涓流充电（小负电流末端补电），对应功率为小负值。"""

    _attr_has_entity_name = True
    _attr_icon = "mdi:current-dc"
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "电池功率"
        self._attr_unique_id = f"{store['vin']}_charge_power"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    def _vi(self):
        """返回 (电流, 电压, 带符号功率kW)。"""
        per = ((self.coordinator.data or {}).get("category") or {}).get("period") or {}
        c, v = per.get("bmsPackCrnt"), per.get("bmsPackVol")
        try:
            p = round(float(c) * float(v) / 1000, 3) if c is not None and v is not None else None
        except (TypeError, ValueError):
            p = None
        return c, v, p

    @property
    def native_value(self) -> float | None:
        c, v, p = self._vi()
        if p is not None:
            return p
        # V/I 缺失时退回官方 power（绝对值，符号未知）
        per = ((self.coordinator.data or {}).get("category") or {}).get("period") or {}
        val = per.get("power")
        if val is None:
            return None
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict:
        cat = (self.coordinator.data or {}).get("category") or {}
        per = cat.get("period") or {}
        hb = cat.get("hvBattery") or {}
        c, v, p = self._vi()
        off = per.get("power")
        direction = "充电" if isinstance(c, (int, float)) and c < 0 else ("放电/静置耗电" if isinstance(c, (int, float)) and c > 0 else "静默")
        return {
            "电池电压": v,
            "电池电流": c,
            "电流方向": direction,
            "功率方向": "充电(负)" if (p is not None and p < 0) else ("放电(正)" if (p is not None and p > 0) else "静默"),
            "官方power": off,
            "数据来源": "电流×电压自算" if p is not None else ("官方power兜底" if off is not None else "无数据"),
            "充电状态": BMS_CHARGE_STATUS_LABELS.get(_charge_status(self.coordinator.data), "未知"),
            "充电状态原始码": _charge_status(self.coordinator.data),
            "充电桩输出电压(V)": per.get("bmsOfbdChrgrOtptVol"),
            "充电桩输出电流(A)": per.get("bmsOfbdChrgrOtptCrnt"),
            "充电桩功率(kW)": _dc_charge_power(per),
            "剩余充电时间(分)": per.get("chargingRemainTime"),
        }

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class DCFastChargePowerSensor(CoordinatorEntity, SensorEntity):
    """直流快充功率（kW）= bmsOfbdChrgrOtptVol × bmsOfbdChrgrOtptCrnt。

    这两个字段是直流充电桩输出，不是 V2L 放电；快充期间应正常显示。
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:current-dc"
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._store = store
        self._attr_name = "直流快充功率"
        # 保留旧 unique_id，避免原 V2L 实体变成孤儿；显示名和语义已纠正。
        self._attr_unique_id = f"{store['vin']}_v2l_power"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self) -> float | None:
        per = ((self.coordinator.data or {}).get("category") or {}).get("period") or {}
        return _dc_charge_power(per)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class ChargeRemainTimeSensor(CoordinatorEntity, SensorEntity):
    """预计剩余充电时间（分钟，chargingRemainTime），仅充电中上报。"""

    _attr_has_entity_name = True
    _attr_icon = "mdi:timer-outline"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_name = "预计剩余充电时间"
        self._attr_unique_id = f"{store['vin']}_charge_remain"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def native_value(self) -> int | None:
        cat = (self.coordinator.data or {}).get("category") or {}
        if _charge_status(self.coordinator.data) not in BMS_ACTIVE_CHARGE_STATES:
            return None
        v = (cat.get("period") or {}).get("chargingRemainTime")
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class BookingTimeSensor(CoordinatorEntity, SensorEntity):
    """预约充电时段（开始/结束），来自 imcuReserSt/SpHour/Minute。"""

    _attr_has_entity_name = True
    _attr_icon = "mdi:clock-time-eight"

    def __init__(self, store: dict, name: str, start: bool):
        super().__init__(store["coordinator"])
        self._start = start
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_booking_{'start' if start else 'end'}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _charge(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("imcuCharge") or {}

    @property
    def native_value(self) -> str | None:
        c = self._charge
        if self._start:
            h, m = c.get("imcuReserStHourDspCmd"), c.get("imcuReserStMinuteDspCmd")
        else:
            h, m = c.get("imcuReserSpHourDspCmd"), c.get("imcuReserSpMinuteDspCmd")
        if h is None:
            return None
        return f"{int(h):02d}:{int(m or 0):02d}"

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class OTASensor(CoordinatorEntity, SensorEntity):
    """OTA 升级提醒详情（只读）。

    只读查询 versionContent + 升级日志 queryByShareId，绝不触发下载/安装。
    state = 简洁状态文案（有待升级 / 已是最新 / 升级中 / 未知）；
    attributes 放完整版本信息、升级日志正文（纯文本）、注意事项、预计时长等。
    """

    _attr_has_entity_name = True
    _attr_name = "OTA升级"
    _attr_icon = "mdi:update"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_unique_id = f"{store['vin']}_ota"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _ota(self) -> dict:
        return (self.coordinator.data or {}).get("ota") or {}

    @staticmethod
    def _html_to_text(html: str) -> str:
        """把升级日志 HTML 转纯文本（去标签/样式，合并空白）。"""
        if not html:
            return ""
        import re
        txt = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.I | re.S)
        txt = re.sub(r"<script[^>]*>.*?</script>", "", txt, flags=re.I | re.S)
        txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)
        txt = re.sub(r"</(p|li|div|tr|h[1-6])>", "\n", txt, flags=re.I)
        txt = re.sub(r"<[^>]+>", "", txt)
        txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        lines = [ln.strip() for ln in txt.splitlines()]
        return "\n".join(ln for ln in lines if ln).strip()

    @property
    def native_value(self) -> str | None:
        ota = self._ota
        if not ota:
            return None
        status = ota.get("otaStatus")
        upgrading = ota.get("upgrading")
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = None
        if upgrading or status == OTA_STATUS_PROCESSING or ota.get("progressing"):
            return "升级中"
        if status == OTA_STATUS_PENDING:
            return "有待升级"
        if ota.get("version"):
            return "已是最新"
        return None

    @property
    def extra_state_attributes(self) -> dict:
        ota = self._ota
        if not ota:
            return {}
        progress = ota.get("progressing") or {}
        nv = ota.get("newVersion") or {}
        attrs: dict = {
            "当前版本": ota.get("version"),
            "otaStatus": ota.get("otaStatus"),
            "升级中": bool(ota.get("upgrading") or progress or ota.get("otaStatus") == OTA_STATUS_PROCESSING),
            "目标版本": ota.get("otaVersion"),
            "版本前缀": ota.get("otaVersionPrefix"),
            "版本后缀": ota.get("otaVersionPostfix"),
            "任务ID": progress.get("taskId") or nv.get("taskId") or ota.get("taskId"),
            "任务类型": ota.get("taskType"),
        }
        if progress:
            attrs["升级进度"] = f"{progress.get('updProgress')}%"
            attrs["已耗时"] = (
                f"{int(progress.get('elapsedHours') or 0)}小时"
                f"{int(progress.get('elapsedMinutes') or 0)}分"
            )
            attrs["剩余时间"] = (
                f"{int(progress.get('remainHours') or 0)}小时"
                f"{int(progress.get('remainMinutes') or 0)}分"
            )
        hours, mins = nv.get("predictHours"), nv.get("predictMinutes")
        if hours is not None or mins is not None:
            attrs["预计耗时"] = f"{int(hours or 0)}小时{int(mins or 0)}分"
        if ota.get("bookTime"):
            try:
                bt = int(ota["bookTime"]) / 1000
                attrs["预约安装时间"] = datetime.fromtimestamp(bt).astimezone().isoformat(timespec="minutes")
            except (TypeError, ValueError, OSError):
                attrs["预约安装时间"] = ota.get("bookTime")
        notice = ota.get("notice") or {}
        if notice.get("content"):
            attrs["升级提示"] = notice["content"]
        if notice.get("items"):
            attrs["升级注意事项"] = "；".join(str(x) for x in notice["items"])
        notes = ota.get("release_notes") or {}
        if notes:
            attrs["升级日志标题"] = notes.get("title")
            body = self._html_to_text(notes.get("content") or "")
            # 只放正文纯文本（无大 HTML），避免 recorder 属性膨胀
            attrs["升级日志"] = body
            if notes.get("createdTime"):
                attrs["日志发布时间"] = notes.get("createdTime")
            if notes.get("version"):
                attrs["日志适用版本"] = "、".join(str(v) for v in notes["version"])
        if ota.get("versionContent"):
            attrs["升级日志链接"] = ota["versionContent"]
        attrs["数据来源"] = "GET /api/vus/v4/ota/versionContent（只读，v3 兼容兜底）"
        return attrs

    @property
    def available(self) -> bool:
        return bool(self._ota) and self.coordinator.last_update_success


class OTAProgressSensor(CoordinatorEntity, SensorEntity):
    """OTA 安装进度（0-100%），直接读 versionContent.progressing.updProgress。"""

    _attr_has_entity_name = True
    _attr_name = "OTA升级进度"
    _attr_icon = "mdi:progress-clock"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_unique_id = f"{store['vin']}_ota_progress"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _ota(self) -> dict:
        return (self.coordinator.data or {}).get("ota") or {}

    @property
    def _progress(self) -> dict:
        return self._ota.get("progressing") or {}

    @property
    def native_value(self) -> float | None:
        progress = self._progress
        if not progress:
            return None
        try:
            value = float(progress.get("updProgress"))
        except (TypeError, ValueError):
            return None
        return max(0.0, min(100.0, round(value, 1)))

    @property
    def extra_state_attributes(self) -> dict:
        ota = self._ota
        progress = self._progress
        if not progress:
            return {}
        attrs = {
            "当前版本": ota.get("version"),
            "目标版本": ota.get("otaVersion"),
            "任务ID": progress.get("taskId") or ota.get("taskId"),
            "升级状态": ota.get("otaStatus"),
            "数据来源": "GET /api/vus/v4/ota/versionContent → progressing.updProgress",
        }
        if progress.get("elapsedHours") is not None or progress.get("elapsedMinutes") is not None:
            attrs["已耗时"] = (
                f"{int(progress.get('elapsedHours') or 0)}小时"
                f"{int(progress.get('elapsedMinutes') or 0)}分"
            )
        if progress.get("remainHours") is not None or progress.get("remainMinutes") is not None:
            attrs["剩余时间"] = (
                f"{int(progress.get('remainHours') or 0)}小时"
                f"{int(progress.get('remainMinutes') or 0)}分"
            )
        return attrs

    @property
    def available(self) -> bool:
        return bool(self._progress) and self.coordinator.last_update_success


def _navi_number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _navi_active(link) -> bool:
    status = str((link.navi or {}).get("status") or "").strip().lower()
    if status in ("nonavi", "no_navi", "not_navigating", "idle", "0"):
        return False
    return bool(status or (link.navi or {}).get("destination") or (link.navi or {}).get("guide"))


def _navi_merged(link) -> dict:
    """目的地轮询数据 + Turn-by-Turn 推送数据，推送字段优先。"""
    navi = link.navi or {}
    merged = dict(navi.get("destination") or {})
    merged.update(navi.get("guide") or {})
    return merged


def _navi_metrics(link) -> dict:
    data = _navi_merged(link)
    total = _navi_number(data.get("totalDist"))
    remain = _navi_number(data.get("remainDist"))
    seconds = _navi_number(data.get("remainRouteTime"))
    arrived = _navi_number(data.get("arrivalTime"))
    progress = None
    traveled = None
    if total is not None and total > 0 and remain is not None:
        traveled = max(0.0, total - remain)
        progress = max(0.0, min(100.0, traveled / total * 100.0))
    return {
        "data": data,
        "total": total,
        "remain": remain,
        "traveled": traveled,
        "seconds": seconds,
        "arrival": arrived,
        "progress": progress,
    }


def _fmt_km(meters: float | None) -> str | None:
    return None if meters is None else f"{meters / 1000.0:.1f} km"


def _fmt_minutes(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    minutes = max(0, int((seconds + 59) // 60))
    if minutes >= 60:
        return f"{minutes // 60} 小时 {minutes % 60} 分钟"
    return f"{minutes} 分钟"


def _fmt_arrival(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        ts = value / 1000.0 if value > 10_000_000_000 else value
        dt = datetime.fromtimestamp(ts)
        prefix = "明日 " if dt.date() == (datetime.now().date() + timedelta(days=1)) else ""
        return prefix + dt.strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return None


class NavigationSensor(SensorEntity):
    """导航状态与距离/时间/进度详情。

    状态来自 navigationStatus；总里程、剩余里程、剩余时间、预计到达来自
    destinationInfo（必须大写 GET）。naviGuideInfoChanged 推送可覆盖剩余距离和时间。
    """

    _attr_has_entity_name = True
    _attr_name = "导航"
    _attr_icon = "mdi:navigation"

    def __init__(self, store: dict):
        self._store = store
        self._link = store.get("link")
        self._attr_unique_id = f"{store['vin']}_navigation"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._link:
            self._unsub = self._link.add_listener(self._on_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return bool(self._link and self._link.available)

    @property
    def native_value(self) -> str | None:
        if not self._link or not (self._link.navi or {}).get("status"):
            return None
        return "导航中" if _navi_active(self._link) else "未导航"

    @property
    def extra_state_attributes(self) -> dict:
        if not self._link:
            return {}
        m = _navi_metrics(self._link)
        data = m["data"]
        poi = data.get("poi") or {}
        attrs = {
            "原始状态": (self._link.navi or {}).get("status"),
            "目的地": poi.get("name") or data.get("destName") or data.get("destination"),
            "目的地地址": poi.get("address"),
            "总里程": _fmt_km(m["total"]),
            "剩余距离": _fmt_km(m["remain"]),
            "已行驶距离": _fmt_km(m["traveled"]),
            "剩余时间": _fmt_minutes(m["seconds"]),
            "预计到达": _fmt_arrival(m["arrival"]),
            "导航进度": None if m["progress"] is None else f"{m['progress']:.1f}%",
            "总里程(米)": m["total"],
            "剩余距离(米)": m["remain"],
            "已行驶距离(米)": m["traveled"],
            "剩余时间(秒)": m["seconds"],
            "导航进度(%)": None if m["progress"] is None else round(m["progress"], 1),
            "数据来源": "navigationStatus + destinationInfo(GET) + naviGuideInfoChanged",
        }
        updated = (self._link.navi or {}).get("updated")
        if updated:
            attrs["数据时间"] = datetime.fromtimestamp(updated).isoformat(timespec="seconds")
        return attrs


class NavigationMetricSensor(SensorEntity):
    """独立导航指标，便于 HA 统计、趋势图和仪表盘。"""

    _attr_has_entity_name = True

    def __init__(self, store: dict, kind: str):
        self._store = store
        self._link = store.get("link")
        self._kind = kind
        cfg = {
            "distance": ("导航剩余距离", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, "mdi:map-marker-distance"),
            "time": ("导航剩余时间", UnitOfTime.MINUTES, SensorDeviceClass.DURATION, "mdi:clock-outline"),
            "progress": ("导航进度", PERCENTAGE, None, "mdi:progress-helper"),
        }[kind]
        self._attr_name, self._attr_native_unit_of_measurement, self._attr_device_class, self._attr_icon = cfg
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_unique_id = f"{store['vin']}_navigation_{kind}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._link:
            self._unsub = self._link.add_listener(self._on_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return bool(self._link and self._link.available and _navi_active(self._link))

    @property
    def native_value(self) -> float | int | None:
        if not self._link:
            return None
        m = _navi_metrics(self._link)
        if self._kind == "distance":
            return None if m["remain"] is None else round(m["remain"] / 1000.0, 1)
        if self._kind == "time":
            return None if m["seconds"] is None else max(0, int((m["seconds"] + 59) // 60))
        return None if m["progress"] is None else round(m["progress"], 1)

    @property
    def extra_state_attributes(self) -> dict:
        if not self._link:
            return {}
        m = _navi_metrics(self._link)
        return {
            "显示值": {
                "distance": _fmt_km(m["remain"]),
                "time": _fmt_minutes(m["seconds"]),
                "progress": None if m["progress"] is None else f"{m['progress']:.1f}%",
            }[self._kind],
            "总里程": _fmt_km(m["total"]),
            "已行驶距离": _fmt_km(m["traveled"]),
            "预计到达": _fmt_arrival(m["arrival"]),
        }


class AccelSensor(SensorEntity):
    """车机加速度（vehicleinfo 域，X=纵向 / Y=横向）。

    数据源：车端主动推送 subscribeAccelerationValueWithX/Y（msg_type=3），
    慢轮询用 getAccelerationValueWithX/Y 兜底。
    注意：静止时读数不为 0（实测 X 0.109 / Y 0.03），存在零偏且疑似含重力分量，
    只能看趋势与相对变化，不能当准确的加速度值用。
    """

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "m/s²"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, store: dict, axis: str):
        self._store = store
        self._link = store.get("link")
        self._axis = axis
        self._attr_name = "纵向加速度" if axis == "x" else "横向加速度"
        self._attr_icon = "mdi:axis-x-arrow" if axis == "x" else "mdi:axis-y-arrow"
        from homeassistant.helpers.device_registry import DeviceInfo

        self._attr_unique_id = f"{store['vin']}_accel_{axis}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        if self._link:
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
        return bool(self._link and self._link.available)

    @property
    def native_value(self):
        if not self._link:
            return None
        return self._link.accel.get(self._axis)

    @property
    def extra_state_attributes(self) -> dict:
        if not self._link:
            return {}
        return {
            "说明": "车机实测读数，静止时存在零偏（未标定），仅供趋势参考",
            "另一轴": self._link.accel.get("y" if self._axis == "x" else "x"),
            "更新时间": self._link.accel.get("updated"),
        }


class VehicleVolumeSensor(SensorEntity):
    """车机音量（volume 域 volumeChanged 查询）。"""

    _attr_has_entity_name = True
    _attr_name = "音量"
    _attr_icon = "mdi:volume-high"

    def __init__(self, store: dict):
        self._store = store
        self._link = store.get("link")
        from homeassistant.helpers.device_registry import DeviceInfo

        self._attr_unique_id = f"{store['vin']}_volume"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        if self._link:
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
        return bool(self._link and self._link.available)

    @property
    def native_value(self):
        if not self._link:
            return None
        return self._link.volume.get("level")

    @property
    def extra_state_attributes(self) -> dict:
        if not self._link:
            return {}
        lo, hi = self._link.volume.get("min"), self._link.volume.get("max")
        return {
            "静音": self._link.volume.get("muted"),
            "范围": f"{lo}~{hi}" if lo is not None and hi is not None else None,
        }


import re as _re

_LRC_RE = _re.compile(r"\[(\d{1,2}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _lrc_current(text: str, pos_ms) -> str | None:
    """按播放进度取 LRC 当前行（取时间戳 <= pos 的最后一句）。"""
    if not text:
        return None
    try:
        pos = int(pos_ms or 0)
    except (TypeError, ValueError):
        pos = 0
    best_ms = -1
    best_txt = None
    for line in text.splitlines():
        stamps = list(_LRC_RE.finditer(line))
        if not stamps:
            continue
        content = _LRC_RE.sub("", line).strip()
        if not content:
            continue
        for m in stamps:
            ms = int(m.group(1)) * 60000 + int(m.group(2)) * 1000
            frac = m.group(3)
            if frac:
                ms += int(frac.ljust(3, "0")[:3])
            if ms <= pos and ms >= best_ms:
                best_ms, best_txt = ms, content
    return best_txt


class LyricSensor(SensorEntity):
    """当前歌词行（music 域 currentSongLyric，LRC 格式）。

    状态是随播放进度变化的当前行，完整 LRC 放在未记录的属性里，避免污染历史库。
    """

    _attr_has_entity_name = True
    _attr_name = "当前歌词"
    _attr_icon = "mdi:music-note"
    _unrecorded_attributes = frozenset({"歌词全文"})

    def __init__(self, store: dict):
        self._store = store
        self._link = store.get("link")
        from homeassistant.helpers.device_registry import DeviceInfo

        self._attr_unique_id = f"{store['vin']}_lyric"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        if self._link:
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
        return bool(self._link and self._link.available)

    @property
    def native_value(self):
        if not self._link:
            return None
        return _lrc_current(self._link.lyric.get("text"), self._link.music.get("position_ms"))

    @property
    def extra_state_attributes(self) -> dict:
        if not self._link:
            return {}
        return {"歌词全文": self._link.lyric.get("text")}
