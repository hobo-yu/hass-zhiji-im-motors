"""开关实体：哨兵模式、慢充预约、方向盘加热、立即/停止充电、冰箱.

冰箱开关约束：远程控制要求车辆下电（usgMd≠启动），启动状态下直接拒绝。
冰箱 climate 组件独立保留，不受此开关影响。
"""
from __future__ import annotations

import asyncio
import logging
from time import monotonic

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .proxy import add_proxies, get_vehicle_stores
from .const import (
    BMS_SLOW_PLUGGED_STATES,
    BOOKING_CMD,
    BOOKING_VALUE_OFF,
    BOOKING_VALUE_ON,
    CHARGE_START,
    CHARGE_STOP,
    DOMAIN,
    FRIDGE_OFF,
    FRIDGE_ON,
    MASSAGE_SEATS,
    USG_MD_LABELS,
    WINDOW_CLOSE,
    WINDOW_CLOSE_TRAVEL_SECONDS,
    WINDOW_OPEN,
    WHEEL_HEAT_OFF,
    WHEEL_HEAT_ON,
)

_LOGGER = logging.getLogger(__name__)


def _int_or_none(value):
    """把车端时段字段转成 int；缺失/非数字返回 None（不能用 0 兜底）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fmt_clock(hour, minute) -> str:
    """安全格式化 HH:MM，字段缺失时返回 --:--（绝不把 '?' 交给 :02d）。"""
    h, m = _int_or_none(hour), _int_or_none(minute)
    if h is None or m is None:
        return "--:--"
    return f"{h:02d}:{m:02d}"


async def async_setup_entry(hass, entry, async_add):
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        ents = [
            ZhijiSentrySwitch(vstore),
            BookingChargingSwitch(vstore),
            SteeringWheelHeatSwitch(vstore),
            ChargeStartStopSwitch(vstore),
            FridgeSwitch(vstore),
            RemotePowerSwitch(vstore),
            WindowSwitch(vstore),
        ]
        if vstore.get("link"):
            for seat, label in MASSAGE_SEATS:
                ents.append(MassageSwitch(vstore, seat, label))
                ents.append(HeatStoneSwitch(vstore, seat, label))
        async_add(ents)

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
    add_proxies(store, async_add, "switch")



class ZhijiSentrySwitch(CoordinatorEntity, SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "哨兵模式"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_unique_id = f"{store['vin']}_sentry"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )

    @property
    def _sentry(self):
        return ((self.coordinator.data or {}).get("category") or {}).get("sentryMode") or {}

    @property
    def is_on(self) -> bool | None:
        # 设置态优先（激活态滞后约 1 分钟）
        st = self._sentry.get("sentryModeSetSts")
        if st is None:
            return None
        return st == 1

    @property
    def extra_state_attributes(self):
        s = self._sentry
        last = self._hass_data.get("last_control") or {}
        return {
            "设置态": s.get("sentryModeSetSts"),
            "激活态": s.get("sentryModeActiveSts"),
            "说明": "开启需约 1 分钟生效，关闭约 8 秒",
            "最近指令结果": str((last.get("result") or {}).get("resultCode") or ""),
        }

    async def async_turn_on(self, **kwargs) -> None:
        await self._send(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._send(False)

    async def _send(self, on: bool) -> None:
        try:
            r = await self.hass.async_add_executor_job(
                lambda: self._client.sentry(self._vin, on)
            )
        except Exception as e:
            _LOGGER.error("哨兵指令失败: %s", e)
            raise HomeAssistantError(f"哨兵模式指令失败: {e}") from e
        self._hass_data["last_control"] = {"command": "SENTRY", "value": 1 if on else 2, **r}
        # 哨兵开启慢（最长 1 分多钟）：加密刷新（5s 间隔连续 3 次）
        for _ in range(3):
            await asyncio.sleep(5)
            await self.coordinator.async_refresh()


class BookingChargingSwitch(CoordinatorEntity, SwitchEntity):
    """慢充预约充电开关（BOOKING_CHARGING_SETTINGS，v3 通道）。

    value = 开关(1开/2关):开始时:开始分:结束时:结束分；时段由 time 实体管理。
    """

    _attr_has_entity_name = True
    _attr_name = "慢充预约充电"
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, store: dict):
        super().__init__(store["coordinator"])
        self._client = store["client"]
        self._vin = store["vin"]
        self._hass_data = store
        self._attr_unique_id = f"{store['vin']}_booking_charging"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._optimistic: bool | None = None

    @property
    def _charge(self) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get("imcuCharge") or {}

    @property
    def is_on(self) -> bool | None:
        v = self._charge.get("imcuReserCtrlDspCmd")
        real = None if v is None else v == 1
        if self._optimistic is not None:
            # 车端已上报一致状态 → 清除乐观值，恢复跟随车况
            if real is not None and real == self._optimistic:
                self._optimistic = None
            else:
                return self._optimistic
        return real

    @property
    def extra_state_attributes(self) -> dict:
        c = self._charge
        last = self._hass_data.get("last_control") or {}
        return {
            "预约开始": _fmt_clock(
                c.get("imcuReserStHourDspCmd"), c.get("imcuReserStMinuteDspCmd")
            ),
            "预约结束": _fmt_clock(
                c.get("imcuReserSpHourDspCmd"), c.get("imcuReserSpMinuteDspCmd")
            ),
            "最近指令结果": str((last.get("result") or {}).get("resultCode") or ""),
        }

    def _send(self, on: bool) -> None:
        c = self._charge
        fields = (
            _int_or_none(c.get("imcuReserStHourDspCmd")),
            _int_or_none(c.get("imcuReserStMinuteDspCmd")),
            _int_or_none(c.get("imcuReserSpHourDspCmd")),
            _int_or_none(c.get("imcuReserSpMinuteDspCmd")),
        )
        # 任一字段未读到就拒绝写：默认 22/6 或把 0 点当缺值都会写错预约时段。
        if any(v is None or not (0 <= v <= 59) for v in fields[1::2]) or any(
            v is None or not (0 <= v <= 23) for v in fields[0::2]
        ):
            raise HomeAssistantError(
                "车端未上报完整的预约时段（开始/结束的时或分缺失），为免写错时间已取消；"
                "请先在车机或 App 里设置一次预约时间后重试。"
            )
        sh, sm, eh, em = fields
        tpl = BOOKING_VALUE_ON if on else BOOKING_VALUE_OFF
        value = tpl.format(sh=sh, sm=sm, eh=eh, em=em)

        def _job():
            r = None
            for dev in ("IOS", "ANDROID"):
                try:
                    r = self._client.control(
                        self._vin, BOOKING_CMD, value,
                        use_control3=False, operate_device=dev, wake_first=False,
                    )
                except Exception as e:
                    _LOGGER.error("预约充电指令失败: %s", e)
                    self._optimistic = None
                    self.schedule_update_ha_state()
                    return
                rc = str((r.get("result") or {}).get("resultCode") or "")
                if rc in ("200", "0"):
                    break
            if r:
                self._hass_data["last_control"] = {"command": BOOKING_CMD, "value": value, **r}
            self.schedule_update_ha_state()

        self.hass.async_add_executor_job(_job)

    async def async_turn_on(self, **kwargs) -> None:
        self._optimistic = True
        self._send(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._optimistic = False
        self._send(False)
        self.async_write_ha_state()

    @property
    def assumed_state(self) -> bool:
        return self._optimistic is not None


class ZhijiControlSwitchBase(CoordinatorEntity, SwitchEntity):
    """控车开关基类：链式发送 control3 主通道 + v3 兑底。"""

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

    def _cat(self, block: str) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get(block) or {}

    async def _send_chain(self, chain: list[tuple[bool, str, str]], device: str | None = None) -> None:
        def _job():
            r = {"result": {}, "pending": False, "eventId": ""}
            for item in chain:
                # 兼容二元组 (ctype, value)——默认走 control3 主通道
                if len(item) == 2:
                    use3, ctype, value = True, item[0], item[1]
                else:
                    use3, ctype, value = item
                r = self._client.control(
                    self._vin, ctype, value, use_control3=use3,
                    operate_device=device or "watch",
                )
                rc = str((r.get("result") or {}).get("resultCode") or "")
                if rc in ("200", "0"):
                    break
            return r
        try:
            r = await self.hass.async_add_executor_job(_job)
        except Exception as e:
            raise HomeAssistantError(f"{self._attr_name} 指令失败: {e}") from e
        self._hass_data["last_control"] = {"command": chain[0][1], "value": chain[0][2], **r}
        rc = str((r.get("result") or {}).get("resultCode") or "")
        if r.get("pending"):
            _LOGGER.info("智己: %s 排队中(22185, TBox深睡延迟执行)", self._attr_name)
        elif rc not in ("200", "0"):
            raise HomeAssistantError(
                f"{self._attr_name} 被拒绝({rc})：{(r.get('result') or {}).get('message')}"
            )
        await self.coordinator.async_request_refresh()

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class SteeringWheelHeatSwitch(ZhijiControlSwitchBase):
    """方向盘加热开关。状态：category.steeringWheel.steeringWheelHeatingStatus（0=关）。"""

    _attr_icon = "mdi:steering"

    def __init__(self, store: dict):
        super().__init__(store, "方向盘加热", "wheel_heat")

    @property
    def is_on(self) -> bool | None:
        st = self._cat("steeringWheel").get("steeringWheelHeatingStatus")
        return None if st is None else st != 0

    async def async_turn_on(self, **kwargs) -> None:
        await self._send_chain([
            (True, "RMT_SEAT", WHEEL_HEAT_ON),          # "3:3:9"
            (False, "STEERING_WHEEL_HEATING", "1"),
        ])

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_chain([
            (True, "RMT_SEAT", WHEEL_HEAT_OFF),         # "3:0:9"
            (False, "STEERING_WHEEL_HEATING", "2"),
        ])


class ChargeStartStopSwitch(ZhijiControlSwitchBase):
    """立即充电/停止充电开关（原车辆首页两个按钮）。

    is_on = bmsChargeStatus==1（慢充中）；仅慢充枪连接时可用，直流快充中不可用。
    """

    _attr_icon = "mdi:current-ac"

    def __init__(self, store: dict):
        super().__init__(store, "立即充电", "charge_start_stop")

    @property
    def _hb(self) -> dict:
        return self._cat("hvBattery")

    @property
    def is_on(self) -> bool | None:
        st = self._hb.get("bmsChargeStatus")
        return None if st is None else str(st) == "1"

    @property
    def available(self) -> bool:
        if not self.coordinator.last_update_success:
            return False
        hb = self._hb
        # 立即充电是慢充指令：仅慢充枪连接时可用。
        # 10=直流快充中，不能据此认为慢充枪已插。
        st = hb.get("bmsChargeStatus")
        try:
            gun_connected = st is not None and int(st) in BMS_SLOW_PLUGGED_STATES
        except (TypeError, ValueError):
            gun_connected = False
        plug_on = bool(hb.get("bmsSlowPlugOn"))
        return gun_connected or plug_on  # 慢充枪未插时隐藏

    async def async_turn_on(self, **kwargs) -> None:
        await self._send_chain([CHARGE_START], device="ANDROID")

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_chain([CHARGE_STOP], device="ANDROID")


class FridgeSwitch(ZhijiControlSwitchBase):
    """冰箱开关（原两个按钮）。指令 value="1:{temp}:{duration}" / "2:8:12.0"。

    约束：远程控制要求车辆下电（车启动时车端不执行）。状态：fridgePowerActrSts（1=开 2=关）。
    冰箱 climate 组件不受影响。
    """

    _attr_icon = "mdi:fridge"

    def __init__(self, store: dict):
        super().__init__(store, "冰箱", "fridge")
        self._optimistic: bool | None = None

    @property
    def _fridge(self) -> dict:
        return self._cat("fridge")

    def _car_running(self) -> bool | None:
        usg = self._cat("basic").get("usgMd")
        if usg is None:
            cat = (self.coordinator.data or {}).get("category") or {}
            usg = cat.get("usgMd")
        return usg == 3 if usg is not None else None

    @property
    def is_on(self) -> bool | None:
        real = self._fridge.get("fridgePowerActrSts")
        if self._optimistic is not None:
            if real is not None and (real == 1) == self._optimistic:
                self._optimistic = None  # 车端已确认
            else:
                return self._optimistic
        return None if real is None else real == 1

    @property
    def assumed_state(self) -> bool:
        return self._optimistic is not None

    async def _send(self, on: bool) -> None:
        if self._car_running() is True:
            self._optimistic = None
            self.async_write_ha_state()
            raise HomeAssistantError(
                "车辆已启动：远程冰箱控制要求车辆下电状态（车端限制，无法绕过）。"
                "请等车辆下电后再操作。"
            )
        cmd, tpl = FRIDGE_ON if on else FRIDGE_OFF
        if on:
            # 0 度是合法设定值，不能用 `or 8` 兜底把它改写成 8 度
            raw_temp = _int_or_none(self._fridge.get("fridgeSetTempActrSts"))
            temp = raw_temp if raw_temp is not None else 8
            duration = self._hass_data.get("fridge_duration") or 12.0
            value = tpl.format(temp=temp, duration=duration)
        else:
            value = tpl  # "2:8:12.0"

        def _job():
            return self._client.control(
                self._vin, cmd, value, use_control3=True, operate_device="ANDROID"
            )
        try:
            r = await self.hass.async_add_executor_job(_job)
        except Exception as e:
            self._optimistic = None
            self.async_write_ha_state()
            raise HomeAssistantError(f"冰箱指令失败: {e}") from e
        self._hass_data["last_control"] = {"command": cmd, "value": value, **r}
        rc = str((r.get("result") or {}).get("resultCode") or "")
        if r.get("pending"):
            _LOGGER.info("冰箱指令排队中(22185)，稍后刷新验证")
        elif rc not in ("200", "0"):
            self._optimistic = None
            self.async_write_ha_state()
            raise HomeAssistantError(
                f"冰箱指令被拒绝({rc})：{(r.get('result') or {}).get('message')}"
            )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs) -> None:
        self._optimistic = True
        self.async_write_ha_state()
        await self._send(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._optimistic = False
        self.async_write_ha_state()
        await self._send(False)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self):
        f = self._fridge
        running = self._car_running()
        cat = (self.coordinator.data or {}).get("category") or {}
        basic = cat.get("basic") or {}
        usg = basic.get("usgMd", cat.get("usgMd"))
        return {
            "约束": "远程控制冰箱需车辆下电",
            "控制可用": running is False,
            "不可用原因": (
                "车辆已启动，远程冰箱需下电" if running is True
                else "车辆使用模式未知，暂时无法确认是否可控制" if running is None
                else None
            ),
            "usgMd": usg,
            "使用模式": USG_MD_LABELS.get(usg, usg),
            "设定温度": f.get("fridgeSetTempActrSts"),
            "实际温度": f.get("fridgeActualTempActrSts"),
        }


class RemotePowerSwitch(ZhijiControlSwitchBase):
    """远程上电/下电开关（2026-11-30 往返实测通过）。

    control3：RMT_CAR_START "1" 上电 / RMT_CAR_STOP "1" 下电，watch 通道即可。
    状态：powerTrain.remoteVehStartStatus（1=远程上电中）。
    """

    _attr_icon = "mdi:car-electric"

    def __init__(self, store: dict):
        super().__init__(store, "远程上下电", "remote_power")

    @property
    def _power_train(self) -> dict:
        return self._cat("powerTrain")

    @property
    def is_on(self) -> bool | None:
        st = self._power_train.get("remoteVehStartStatus")
        return None if st is None else st == 1

    @property
    def extra_state_attributes(self) -> dict:
        pt = self._power_train
        return {
            "远程上电状态": pt.get("remoteVehStartStatus"),
            "整车就绪": pt.get("eptReadyStatus"),
        }

    async def async_turn_on(self, **kwargs) -> None:
        await self._send_chain([(True, "RMT_CAR_START", "1")])

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_chain([(True, "RMT_CAR_STOP", "1")])


class WindowSwitch(ZhijiControlSwitchBase):
    """车窗全开/全关开关。

    is_on：只要有一个车窗非 0%（通风位或其它开度）就是开；
    全部窗 0.0% 才是关。开度缺失时回退 window 区块的 WndOpenSts。
    turn_on = RMT_WINDOW "3:254"（全开），turn_off = "2:254"（全关）。
    关窗有行程时间：全关指令发出后 WINDOW_CLOSE_TRAVEL_SECONDS 内
    乐观显示"关"（期间车况仍报"开"），窗口结束回读真实状态；
    开窗位置立即 >0%，状态自然跟随，无需延迟。
    """

    _attr_icon = "mdi:window-open"

    @property
    def icon(self) -> str:
        # 动态图标：关窗行程期/已关=闭合车窗，开=打开车窗
        return "mdi:window-closed" if self.is_on is False else "mdi:window-open"

    _POSITIONS = (
        "frontLeftWindowPosition",
        "frontRightWindowPosition",
        "rearLeftWindowPosition",
        "rearRightWindowPosition",
    )
    _OPEN_STS = ("flWndOpenSts", "frWndOpenSts", "rlWndOpenSts", "rrWndOpenSts")

    def __init__(self, store: dict):
        super().__init__(store, "车窗", "window")
        self._close_until = 0.0  # monotonic 时刻：关窗乐观窗口截止时间
        self._close_timer_cancel = None

    def _cat(self, block: str) -> dict:
        return ((self.coordinator.data or {}).get("category") or {}).get(block) or {}

    @property
    def is_on(self) -> bool | None:
        # 关窗行程期内乐观显示关；窗口结束后回读真实开度
        if monotonic() < self._close_until:
            return False
        period = self._cat("period")
        vals = []
        for k in self._POSITIONS:
            v = period.get(k)
            if v is not None:
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    pass
        if vals:
            return any(v > 0 for v in vals)
        # 开度缺失时用慢速通道开关状态备用
        win = self._cat("window")
        sts = [win.get(k) for k in self._OPEN_STS]
        if any(s is not None for s in sts):
            return any(int(s or 0) != 0 for s in sts)
        return None

    async def async_turn_on(self, **kwargs) -> None:
        # 开窗无延迟：若有关窗乐观窗口，立即清除并回读真实状态
        self._clear_close_window()
        await self._send_chain([(True, "RMT_WINDOW", WINDOW_OPEN)])

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_chain([
            (True, "RMT_WINDOW", WINDOW_CLOSE),
            (False, "WINDOW_SWITCH", "1"),
        ])
        self._start_close_window()

    def _start_close_window(self) -> None:
        """关窗指令已发出：进入乐观窗口，期间显示"关"，结束时强制刷新回读真实状态."""
        self._close_until = monotonic() + WINDOW_CLOSE_TRAVEL_SECONDS
        if self._close_timer_cancel is not None:
            self._close_timer_cancel()
        self._close_timer_cancel = async_call_later(
            self.hass,
            WINDOW_CLOSE_TRAVEL_SECONDS,
            self._close_window_finished,
        )
        self.async_write_ha_state()

    @callback
    def _close_window_finished(self, *args) -> None:
        """行程窗口结束：回读真实开度（若车窗没关上会及时纠正显示）。"""
        self._close_timer_cancel = None
        self._close_until = 0.0
        self.async_write_ha_state()

    def _clear_close_window(self) -> None:
        self._close_until = 0.0
        if self._close_timer_cancel is not None:
            self._close_timer_cancel()
            self._close_timer_cancel = None


# ==================== 座椅按摩（仅车机 MQTT，四座） ====================

class _MassageSwitchBase(SwitchEntity):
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
    def extra_state_attributes(self) -> dict:
        return {
            "MQTT在线": self._link.available,
            "原始部位值": self._state.get("body"),
            "原始模式值": self._state.get("mode"),
            "原始力度值": self._state.get("strength"),
        }


class MassageSwitch(_MassageSwitchBase):
    """座椅按摩总开关。关闭发 "0"（运行中发 off 偶发被忽略），关闭后部位/模式一并清空。"""

    _attr_icon = "mdi:seat-recline-extra"

    def __init__(self, store: dict, seat: str, label: str):
        super().__init__(store, seat, label)
        self._attr_name = f"座椅按摩·{label}"
        self._attr_unique_id = f"{store['vin']}_massage_{seat}"

    @property
    def is_on(self) -> bool | None:
        return self._state.get("on")

    async def async_turn_on(self, **kwargs) -> None:
        await self._link.async_massage_switch(self._seat, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self._link.async_massage_switch(self._seat, False)
        self.async_write_ha_state()


class HeatStoneSwitch(_MassageSwitchBase):
    """热石按摩（独立开关，与按摩总开关无强制先后关系）。"""

    _attr_icon = "mdi:fire"

    def __init__(self, store: dict, seat: str, label: str):
        super().__init__(store, seat, label)
        self._attr_name = f"座椅热石按摩·{label}"
        self._attr_unique_id = f"{store['vin']}_heat_stone_{seat}"

    @property
    def is_on(self) -> bool | None:
        return self._state.get("stone")

    async def async_turn_on(self, **kwargs) -> None:
        await self._link.async_massage_stone(self._seat, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self._link.async_massage_stone(self._seat, False)
        self.async_write_ha_state()
