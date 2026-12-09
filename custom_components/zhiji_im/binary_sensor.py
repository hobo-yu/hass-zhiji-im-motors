"""二值传感器：四车门/机舱盖/后备箱（door 区块，0=关 1=开）、慢充枪插入、直流快充中.

注：云端车门只有开/关两态，无开启幅度；油箱盖云端无状态字段。
「慢充枪」（device_class=plug）看 bmsChargeStatus，不看充电口小门开合；
状态 10 是直流快充中，不计入慢充枪插枪状态。
"""
from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .proxy import add_proxies, get_vehicle_stores
from .const import BMS_DC_PLUGGED_STATES, BMS_SLOW_PLUGGED_STATES, DOMAIN, OTA_STATUS_PENDING

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        entities = [
            ZhijiBinarySensor(vstore, "左前门", "frontLeftDoorStatus", BinarySensorDeviceClass.DOOR),
            ZhijiBinarySensor(vstore, "右前门", "frontRightDoorStatus", BinarySensorDeviceClass.DOOR),
            ZhijiBinarySensor(vstore, "左后门", "rearLeftDoorOpenStatus", BinarySensorDeviceClass.DOOR),
            ZhijiBinarySensor(vstore, "右后门", "rearRightDoorOpenStatus", BinarySensorDeviceClass.DOOR),
            ZhijiBinarySensor(vstore, "机舱盖", "bonnetOpenStatus", BinarySensorDeviceClass.OPENING),
            ZhijiBinarySensor(vstore, "后备箱", "trunkOpenStatus", BinarySensorDeviceClass.OPENING),
            ChargeGunPlugBinarySensor(vstore),
            DCFastChargePlugBinarySensor(vstore),
            DCFastChargeBinarySensor(vstore),
            DailySignPendingBinarySensor(vstore),
            OtaPendingBinarySensor(vstore),
        ]
        if vstore.get("link"):
            entities.append(SuperEcoBinarySensor(vstore))
        async_add(entities)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "binary_sensor")



class ZhijiBinarySensor(CoordinatorEntity, BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        store: dict,
        name: str,
        field: str,
        device_class: BinarySensorDeviceClass | None,
    ):
        super().__init__(store["coordinator"])
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"{store['vin']}_{field}"
        self._attr_device_class = device_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _value(self):
        return (((self.coordinator.data or {}).get("category") or {}).get("door") or {}).get(self._field)

    @property
    def is_on(self) -> bool | None:
        v = self._value
        if v is None:
            return None
        try:
            return int(v) == 1
        except (TypeError, ValueError):
            return None

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self._value is not None


class ChargeGunPlugBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """慢充枪是否插入（device_class=plug，实体名称「慢充枪」）。

    判定依据为充电状态码 bmsChargeStatus：
      1 慢充中 / 2 充电完成 / 3 涓流充电 / 7 静置放电(枪连) / 9 枪已连接未充电 → 慢充枪已插
      0 未充电 / 5 静置放电 / 10 直流快充中 → 慢充枪未插
    """

    _attr_has_entity_name = True
    # 仅实体显示名改为「慢充枪」；unique_id 保留原值，避免实体 ID / 历史 / 页面引用变化
    _attr_name = "慢充枪"
    _attr_device_class = BinarySensorDeviceClass.PLUG

    # 慢充枪连着的充电状态码；10=直流快充中，明确排除。
    _PLUGGED_STATES = BMS_SLOW_PLUGGED_STATES

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        # 保留原 unique_id，避免实体 ID 变化导致历史/页面引用丢失
        self._attr_unique_id = f"{store['vin']}_chargeCapOpenStatus"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _status(self):
        cat = (self.coordinator.data or {}).get("category") or {}
        hb = cat.get("hvBattery") or {}
        # 优先 hvBattery.bmsChargeStatus，兼容旧版 period 区块
        v = hb.get("bmsChargeStatus")
        if v is None:
            v = (cat.get("period") or {}).get("bmsChargeStatus")
        return v

    @property
    def is_on(self) -> bool | None:
        v = self._status
        if v is None:
            return None
        try:
            return int(v) in self._PLUGGED_STATES
        except (TypeError, ValueError):
            return None

    @property
    def available(self) -> bool:
        # 与其他实体一致：缓存托底也算成功
        return self.coordinator.last_update_success


class DCFastChargeBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """直流快充中（bmsChargeStatus==10）。

    旧版曾把 bmsOfbdChrgrOtptVol/Crnt 误判为 V2L 放电；
    这两个字段实际是直流充电桩输出，因此这里改为按快充状态码判断。
    """

    _attr_has_entity_name = True
    _attr_name = "直流快充中"
    _attr_device_class = BinarySensorDeviceClass.POWER
    _attr_icon = "mdi:current-dc"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        # 保留旧 unique_id，避免原 V2L 实体变成孤儿；显示名和语义已纠正。
        self._attr_unique_id = f"{store['vin']}_v2l_discharge"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _status(self):
        cat = (self.coordinator.data or {}).get("category") or {}
        v = (cat.get("hvBattery") or {}).get("bmsChargeStatus")
        if v is None:
            v = (cat.get("period") or {}).get("bmsChargeStatus")
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def is_on(self) -> bool | None:
        status = self._status
        return None if status is None else status == 10

    @property
    def extra_state_attributes(self) -> dict:
        cat = (self.coordinator.data or {}).get("category") or {}
        per = cat.get("period") or {}
        return {
            "充电状态原始码": self._status,
            "充电桩输出电压(V)": per.get("bmsOfbdChrgrOtptVol"),
            "充电桩输出电流(A)": per.get("bmsOfbdChrgrOtptCrnt"),
        }


class DCFastChargePlugBinarySensor(DCFastChargeBinarySensor):
    """快充枪是否连接：8=停止充电仍插枪，10=快充中。

    与“直流快充中”分开：前者回答有没有插枪，后者回答是否正在充电。
    """

    _attr_name = "快充枪"
    _attr_device_class = BinarySensorDeviceClass.PLUG
    _attr_icon = "mdi:ev-plug-ccs2"

    def __init__(self, store: dict):
        super().__init__(store)
        self._attr_unique_id = f"{store['vin']}_dc_fast_charge_plug"

    @property
    def is_on(self) -> bool | None:
        status = self._status
        return None if status is None else status in BMS_DC_PLUGGED_STATES

    @property
    def extra_state_attributes(self) -> dict:
        cat = (self.coordinator.data or {}).get("category") or {}
        hb = cat.get("hvBattery") or {}
        return {
            "充电状态原始码": self._status,
            "停止原因原始码": hb.get("bmsChrgSpRsn"),
            "判定依据": "实测 8=停止充电仍插枪，10=快充中；其他状态待补充",
        }


class DailySignPendingBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """今日待签提醒（home/info.needSign，账号级）。

    开=今日未签到，可配自动化：变开时按下 button.每日签到 实现自动签到。
    """

    _attr_has_entity_name = True
    _attr_name = "今日待签"
    _attr_icon = "mdi:checkbox-marked-circle-outline"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_unique_id = f"{store['vin']}_daily_sign_pending"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def is_on(self) -> bool | None:
        home = (self.coordinator.data or {}).get("home_info")
        if not home or "needSign" not in home:
            return None
        return bool(home.get("needSign"))

    @property
    def extra_state_attributes(self) -> dict:
        home = (self.coordinator.data or {}).get("home_info") or {}
        attrs = {"数据来源": "GET /api/csop-unify/home/info"}
        if home.get("signUrl"):
            attrs["签到页"] = home.get("signUrl")
        return attrs

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class OtaPendingBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """OTA 待升级提醒：有待升级=on。只读，不触发任何升级动作。"""

    _attr_has_entity_name = True
    _attr_name = "OTA待升级"
    _attr_icon = "mdi:update"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._attr_unique_id = f"{store['vin']}_ota_pending"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _ota(self) -> dict:
        return (self.coordinator.data or {}).get("ota") or {}

    @property
    def is_on(self) -> bool | None:
        ota = self._ota
        if not ota or ota.get("otaStatus") is None:
            return None
        try:
            pending = int(ota.get("otaStatus")) == OTA_STATUS_PENDING and not ota.get("upgrading")
        except (TypeError, ValueError):
            return None
        return bool(pending)

    @property
    def extra_state_attributes(self) -> dict:
        ota = self._ota
        if not ota:
            return {}
        return {
            "当前版本": ota.get("version"),
            "目标版本": ota.get("otaVersion"),
        }

    @property
    def available(self) -> bool:
        return bool(self._ota) and self.coordinator.last_update_success


class SuperEcoBinarySensor(BinarySensorEntity):
    """超级节能模式（vehicleinfo 域 carDeviceModeChanged → isSuperECO）。"""

    _attr_has_entity_name = True
    _attr_name = "超级节能"
    _attr_icon = "mdi:leaf"

    def __init__(self, store: dict):
        self._store = store
        self._link = store.get("link")
        self._attr_unique_id = f"{store['vin']}_super_eco"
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
    def is_on(self) -> bool | None:
        if not self._link:
            return None
        return self._link.veh_mode.get("super_eco")
