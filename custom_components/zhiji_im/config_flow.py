"""配置流程：手表扫码 / 手动 token / 手机号短信 三种登录，统一车库多选."""
from __future__ import annotations

import base64 as _b64
import logging
import secrets as _secrets
import socket
import time
import urllib.parse
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.http import auth as http_auth
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    DeviceFilterSelectorConfig,
    DeviceSelector,
    QrCodeSelector,
    QrCodeSelectorConfig,
    QrErrorCorrectionLevel,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import tmp_devices
from .api import IMCloudClient, IMCloudError
from .const import (
    BIND_BRAND,
    BIND_MODEL,
    BIND_QR_TEMPLATE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PATH_STATUS_V6,
    RC_INVALID_TOKEN,
    TMP_BIND_BRAND,
    TMP_BIND_MODEL,
)
from .http import CAPTCHA_VIEW_PATH, store_captcha
from .proxy import PROXY_DOMAINS, normalize_esphome_entities

_LOGGER = logging.getLogger(__name__)


def _mask_credential(value: object) -> str:
    """脱敏凭据类标识（deviceId 可当凭据用，日志里不能出现完整值）。"""
    text = str(value or "")
    if len(text) <= 8:
        return "***"
    return f"{text[:4]}…{text[-4:]}"


MODE_BIND = "watch_bind"
MODE_TOKEN = "manual_token"
MODE_PHONE = "phone_sms"


async def async_discover_cars(hass) -> list[str]:
    """局域网发现车机：mDNS 主机名 + AirPlay/RAOP 服务浏览，最后探测 8883。"""

    def _job() -> list[str]:
        ips: list[str] = []
        for host in ("immotors.lan", "immotors.local", "immotors"):
            try:
                for info in socket.getaddrinfo(host, None, socket.AF_INET):
                    ips.append(info[4][0])
            except Exception:  # noqa: BLE001
                pass
        try:
            from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

            found: list[str] = []

            class _Listener(ServiceListener):
                def add_service(self, zc, type_, name):
                    try:
                        info = zc.get_service_info(type_, name)
                    except Exception:  # noqa: BLE001
                        return
                    if not info:
                        return
                    low = name.lower()
                    if low.startswith("im ") or "ls9" in low or "immotors" in low:
                        found.extend(info.parsed_addresses())

                def update_service(self, *args):
                    return

                def remove_service(self, *args):
                    return

            zc = Zeroconf()
            ServiceBrowser(
                zc, ["_airplay._tcp.local.", "_raop._tcp.local."], _Listener()
            )
            time.sleep(4)
            zc.close()
            ips.extend(found)
        except Exception:  # noqa: BLE001
            pass
        # 车机热点网关（HA 在热点网络内时可达；在本机为路由器时不生效会被探测过滤）
        ips.append("192.168.100.1")
        out: list[str] = []
        for ip in dict.fromkeys(ips):
            try:
                with socket.create_connection((ip, 8883), timeout=1.5):
                    out.append(ip)
            except Exception:  # noqa: BLE001
                continue
        return out

    return await hass.async_add_executor_job(_job)


def _parse_hosts(raw) -> list[str]:
    """把多行/逗号分隔的 IP 文本解析成去重保序列表。"""
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = str(raw or "").replace(",", " ").replace("，", " ").split()
    return list(dict.fromkeys(str(p).strip() for p in parts if str(p).strip()))


class ZhijiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self._client: IMCloudClient | None = None
        self._device_id: str | None = None
        self._bind_code: str | None = None
        self._bind_url: str | None = None
        self._bind_created_at: float = 0.0
        self._vin: str | None = None
        self._reauth_entry: config_entries.ConfigEntry | None = None
        self._pending_entry: dict | None = None
        # reauth 扫码专用：临时 deviceId（HA-TmpBind）+ 扫码账号的 accountId
        self._tmp_device_id: str | None = None
        self._scan_account_id: str | None = None
        # reauth 最终写回条目的 deviceId（原条目没有 device_id 时才会新生成）
        self._reauth_new_device_id: str | None = None
        # reauth：新 token 反查到的账号信息（uid/superId/昵称），供账号自动对比 + 写回 entry
        self._reauth_new_account: dict = {}
        # 手机号登录状态
        self._login_client: IMCloudClient | None = None
        self._login_phone: str | None = None
        self._sms_state: str | None = None
        self._sms_sent_at: float = 0.0
        self._captcha_state: str | None = None
        self._captcha_png: str | None = None
        self._captcha_token: str | None = None
        # 车库多选（token → 车辆列表）
        self._vehicles: list[dict] = []

    def _reauth_target_device_id(self) -> str | None:
        """reauth 结束后要写回、并用于自动续期的 deviceId。

        优先复用原条目已有的 deviceId（云端已绑定，续期直接可用）；
        原条目没有（例如被手工删掉、需要重建绑定）时，本次流程新生成一个并缓存，
        保证「扫码 / 手机号 / 手动 token」三条路径拿到的是同一个值。
        """
        if self._reauth_entry is None:
            return self._device_id
        old = self._reauth_entry.data.get("device_id")
        if old:
            return old
        if self._reauth_new_device_id is None:
            self._reauth_new_device_id = _secrets.token_hex(16)
        return self._reauth_new_device_id

    def _prepare_device_id(self) -> str:
        """统一生成/复用 deviceId（三种登录方式完全一致，与手表通道相同）。

        - reauth：复用原 entry 的 deviceId —— 它已绑定在该账号下，自动续期靠它；
          原 entry 缺失 deviceId 时新生成一个（见 _reauth_target_device_id），
          重新绑定成功后由 _finish_reauth 写回条目。
        - 新建：每次配置流程独立随机生成（128bit，跨账号/跨实例不碰撞）。
        """
        if self._reauth_entry is not None:
            self._device_id = self._reauth_target_device_id()
        elif self._device_id is None:
            self._device_id = _secrets.token_hex(16)
        return self._device_id

    # ---------- reauth 公共辅助（账号校验 / 老 ID 重绑 / 临时 ID 清理 / 原地更新） ----------
    @property
    def _reauth_vin(self) -> str:
        """reauth 要原地保留的车 VIN（账号一致性判据的锚点）。"""
        if self._reauth_entry is None:
            return ""
        d = self._reauth_entry.data
        return str(d.get("vin") or (d.get("vins") or [""])[0] or "").upper()

    def _reauth_account_ids(self, token: str) -> dict:
        """用新 token 反查账号信息（executor 里跑），供 reauth 自动对比新旧账号。"""
        try:
            return IMCloudClient(token=token).get_account_info()
        except Exception:
            _LOGGER.debug("reauth: 反查账号信息失败", exc_info=True)
            return {}

    async def _reauth_account_ok(self, token: str) -> bool:
        """reauth 账号一致性判据：自动对比新 token 账号与原条目账号。

        1) 用新 token 反查账号信息（uid=accountId / superId）；
        2) 与原 entry 存的 account_id(uid) / super_id 比对：
           - 有可比对的账号 ID 且匹配 → True（账号一致）；
           - 有可比对的账号 ID 但都不匹配 → False（账号不一致，立即拦截）；
        3) 反查不到任何账号 ID（接口异常/无字段）→ 降级用 VIN 访问判据
           （_verify 用 get_status(vin)，已端到端验证可靠）。
        """
        info = await self.hass.async_add_executor_job(self._reauth_account_ids, token)
        new_uid = str(info.get("accountId") or "")
        new_super = str(info.get("superId") or "")
        # 缓存下来给 _finish_reauth 写回 entry（便于以后 reauth 双字段比对）
        self._reauth_new_account = info

        d = self._reauth_entry.data if self._reauth_entry else {}
        old_account_id = str(d.get("account_id") or "")
        old_super = str(d.get("super_id") or "")

        # 兼容历史数据：老 entry.account_id 语义不统一（扫码/手动token=uid，手机号=superId）。
        # 因此把老的 account_id 同时与新 uid、新 superId 比对，任一匹配即同一账号；
        # 若老 entry 已有独立 super_id 字段，再补一对 superId 比对。
        new_ids = {x for x in (new_uid, new_super) if x}
        checks = []
        if old_account_id and new_ids:
            checks.append(old_account_id in new_ids)
        if old_super and new_super:
            checks.append(old_super == new_super)
        if checks:
            matched = any(checks)
            _LOGGER.info(
                "reauth 账号自动对比: 新(uid=%s,super=%s) 旧(account_id=%s,super=%s) -> %s",
                new_uid, new_super, old_account_id, old_super, "一致" if matched else "不一致",
            )
            return matched

        # 无账号 ID 可比（老 entry 没存 / 反查失败）→ 降级 VIN 判据
        vin = self._reauth_vin
        if vin:
            ok = await self._verify(token, vin)
            return ok is True
        return True  # 无 VIN 可比对，放行（极少见）

    def _rebind_old_device(self, token: str) -> bool:
        """用新 token + 目标 deviceId 走一遍自绑定，让它可自动续期。

        目标 ID 一般是原条目的老 deviceId；原条目没有（被手工删除等）时用本次新生成的
        ID 重新绑定，由 _finish_reauth 写回条目——即"重绑会产出新的 deviceId"。

        幂等：先解绑可能仍存在的旧绑定（22081=本来就没绑，无害），再重新绑定，
        避免"token 失效但 deviceId 还在云端"时 bind 返回 22080。
        """
        old_id = self._reauth_target_device_id()
        if not old_id:
            return False
        client = IMCloudClient(token=token, device_id=old_id)
        try:
            client.unbind_device(old_id)
        except IMCloudError:
            pass  # 22081 未绑定等，忽略
        except Exception:
            _LOGGER.debug("reauth: 解绑老 deviceId 预清理失败", exc_info=True)
        return client.self_bind_device()  # 正式品牌 HomeAssistant

    def _cleanup_tmp_device(self, token: str, only_self: bool = False) -> None:
        """用刚拿到的新 token 解绑临时设备，并从登记簿销账。

        默认清理登记簿里的**所有**遗留项：绑定成功这一刻是唯一"手里握着有效
        token"的时机，顺手把之前崩溃遗留的 HA-TmpBind 一起清掉。必须用新
        token——旧的往往已失效，解不了绑。返回 22081（未绑定 / 不属于本账号）
        视为已无需处理，同样销账，避免死记录反复重试。

        only_self=True 用于「账号校验不通过」的场合：这时手里的 token 属于
        错误账号，用它去清本账号的登记项只会拿到 22081 而被误判成"已清理"，
        从而把真正的残留从登记簿里抹掉。所以此时只处理本次自己刚绑的临时 ID。
        """
        ids = (
            [self._tmp_device_id] if only_self else tmp_devices.load(self.hass.config.config_dir)
        )
        if not only_self and self._tmp_device_id and self._tmp_device_id not in ids:
            ids.append(self._tmp_device_id)
        done: list[str] = []
        for did in ids:
            try:
                IMCloudClient(token=token, device_id=did).unbind_device(did)
                done.append(did)
                _LOGGER.info("reauth: 临时 deviceId %s 已从云端清理", _mask_credential(did))
            except IMCloudError as e:
                if e.code == "22081":
                    done.append(did)
                else:
                    _LOGGER.debug("reauth: 清理临时 deviceId %s 失败: %s", _mask_credential(did), e)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("reauth: 清理临时 deviceId %s 异常", _mask_credential(did), exc_info=True)
        if done:
            tmp_devices.discard(self.hass.config.config_dir, done)
        self._tmp_device_id = None

    async def _finish_reauth(self, token: str) -> FlowResult:
        """原地更新原 entry 的 token（device_id / vin / account_id 全部保留），reload 完成。

        原条目缺 device_id（被手工删除、需要重建绑定）时，把本次已成功自绑定的
        新 ID 写回，保证重绑后自动续期链路完整。

        同时把新反查到的账号信息写回：account_id(uid)/super_id 便于以后账号自动对比，
        昵称/手机号便于用户在界面辨认当前账号。仅写非空值，不破坏已有字段。
        """
        entry = self._reauth_entry
        data = dict(entry.data)
        data["token"] = token
        dev = self._reauth_target_device_id()
        if dev:
            data["device_id"] = dev
        info = getattr(self, "_reauth_new_account", {}) or {}
        if info.get("accountId"):
            data["account_id"] = info["accountId"]
        if info.get("superId"):
            data["super_id"] = info["superId"]
        if info.get("nickname"):
            data["account_nickname"] = info["nickname"]
        if info.get("phoneNumber"):
            data["account_phone"] = info["phoneNumber"]
        self.hass.config_entries.async_update_entry(entry, data=data)
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")

    async def _back_to_choice(self) -> FlowResult:
        """回到「选择认证方式」页，并清掉本次通道的全部中间态。

        扫码已申请的绑定码必须丢弃：它是在当时的 deviceId（reauth 时是临时 ID）下
        签发的，而下次进入任一通道都会重新确定目标 deviceId —— 若复用旧码，
        会出现「码里的 deviceId」与「实际要绑的 deviceId」不一致。
        短信/图形验证码状态一并清空，避免串用上一次的会话。
        """
        self._client = None
        self._device_id = None
        self._bind_code = None
        self._bind_url = ""
        self._bind_created_at = 0.0
        if self._tmp_device_id:
            # 扫码还没走完，云端没有产生绑定关系，只需从登记簿销账
            await self.hass.async_add_executor_job(
                tmp_devices.discard,
                self.hass.config.config_dir,
                [self._tmp_device_id],
            )
        self._tmp_device_id = None
        self._scan_account_id = None
        self._reauth_new_device_id = None
        self._login_client = None
        self._login_phone = None
        self._sms_state = None
        self._sms_sent_at = 0.0
        self._captcha_state = None
        self._captcha_png = None
        if self._reauth_entry is not None:
            return await self.async_step_reauth()
        return await self.async_step_user()

    def _back_field(self) -> dict:
        """表单里的「返回」开关。各通道第一步都带上，勾选即回到方式选择页。"""
        return {vol.Optional("go_back", default=False): bool}

    def _bind_brand_model(self) -> tuple[str, str]:
        """reauth 扫码用的临时 deviceId 登记为 HA-TmpBind，正式设备仍 HomeAssistant。"""
        if self._tmp_device_id:
            return TMP_BIND_BRAND, TMP_BIND_MODEL
        return BIND_BRAND, BIND_MODEL

    def _issue_bind(self) -> dict:
        """申请一个新的绑定码（同一 deviceId 会作废旧码，必须同步重绘二维码）。

        返回接口 data；异常由调用方处理。
        brand/model 由 _bind_brand_model 决定（临时 ID / 正式设备）。
        """
        data = self._client.bind_auth_code()
        self._bind_code = data.get("bindAuthCode")
        self._bind_created_at = time.monotonic()
        brand, model = self._bind_brand_model()
        self._bind_url = BIND_QR_TEMPLATE.format(
            device_id=self._device_id,
            code=self._bind_code,
            brand=brand,
            model=model,
        )
        return data

    def _qr_selector(self):
        """用 HA 内建 QrCodeSelector 在表单内联渲染绑定二维码。

        二维码数据直接编码进选择器配置由前端渲染，不再写入 /config/www
        （该目录经 /local/ 免登录公开，且二维码含永久 deviceId 凭据）。
        """
        return QrCodeSelector(
            config=QrCodeSelectorConfig(
                data=self._bind_url or "",
                scale=6,
                error_correction_level=QrErrorCorrectionLevel.QUARTILE,
            )
        )

    async def _qr_placeholders(self) -> dict:
        """绑定的文本占位符（二维码本身由 QrCodeSelector 渲染）。"""
        return {
            "bind_url": self._bind_url,
            "code": self._bind_code,
        }

    # ---------- Token 失效后的原地重新绑定 ----------
    async def async_step_reauth(self, user_input=None) -> FlowResult:
        """HA 检测到 22061 时进入：选择登录方式重新拿 token，原地更新当前条目。

        不删除、不新建配置条目，因此实体 ID / 历史数据 / ESPHome 代理映射全部保留。
        三种方式都支持：扫码（临时 ID 承接）、手机号、手动 token（前面直接校验账号）。

        ⚠️ HA 初始化 reauth flow 时会把条目的 data 当作第一个入参传进来
        （config_entries.py: flow.async_init(..., data=self.data)），那不是用户提交，
        必须丢掉；只有真正含 "mode" 的才算表单提交——否则会 KeyError('mode')
        导致 flow 起不来，UI 上也看不到"重新验证"入口。
        """
        if user_input is not None and "mode" not in user_input:
            user_input = None
        entry_id = self.context.get("entry_id")
        self._reauth_entry = (
            self.hass.config_entries.async_get_entry(entry_id) if entry_id else None
        )
        if self._reauth_entry is None:
            return self.async_abort(reason="reauth_entry_missing")
        # 每次 reauth 重置临时状态
        self._tmp_device_id = None
        self._scan_account_id = None
        if user_input is not None:
            mode = user_input["mode"]
            if mode == MODE_BIND:
                return await self.async_step_bind_start()
            if mode == MODE_PHONE:
                return await self.async_step_phone()
            return await self.async_step_token()
        return self.async_show_form(
            step_id="reauth",
            data_schema=vol.Schema(
                {
                    vol.Required("mode"): vol.In(
                        {
                            MODE_BIND: "智己汽车App内扫码（推荐，独立会话）",
                            MODE_PHONE: "手机号 + 短信验证码登录",
                            MODE_TOKEN: "手动粘贴 Token",
                        }
                    )
                }
            ),
        )

    async def async_step_user(self, user_input=None) -> FlowResult:
        errors = {}
        if user_input is not None:
            mode = user_input["mode"]
            if mode == MODE_BIND:
                return await self.async_step_bind_start()
            if mode == MODE_PHONE:
                return await self.async_step_phone()
            return await self.async_step_token()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("mode"): vol.In(
                        {
                            MODE_BIND: "智己汽车App内扫码（推荐，独立会话）",
                            MODE_PHONE: "手机号 + 短信验证码登录",
                            MODE_TOKEN: "手动粘贴 Token",
                        }
                    )
                }
            ),
            errors=errors,
        )

    # ---------- 方式 A：手表绑定 ----------
    async def async_step_bind_start(self, user_input=None) -> FlowResult:
        # 已有会话且绑定码仍新鲜时复用，避免重复申请把正在扫的码作废
        if self._client is not None and self._bind_code and time.monotonic() - self._bind_created_at < 150:
            return await self._bind_wait_form(180)
        if self._reauth_entry is not None:
            # reauth 扫码：用全新临时 deviceId 承接扫码账号，绝不碰老 deviceId。
            # 老 ID 可能被错误账号扫走，故先用临时 ID 拿 token+账号，校验通过后再
            # 用新 token + 老 ID 重绑；账号不对则用错误账号 token 删临时 ID 并报错。
            self._tmp_device_id = _secrets.token_hex(16)
            self._device_id = self._tmp_device_id
            # 先登记再申请码：万一后续崩了（重启/超时/进程被杀），
            # 下次加载集成或下次扫码仍能按登记簿把这个 ID 从云端清掉。
            await self.hass.async_add_executor_job(
                tmp_devices.add, self.hass.config.config_dir, self._tmp_device_id
            )
        else:
            # 新建：统一生成随机 deviceId（与手表通道一致）
            self._prepare_device_id()
        self._client = IMCloudClient(device_id=self._device_id)
        try:
            data = await self.hass.async_add_executor_job(self._issue_bind)
        except Exception as e:
            _LOGGER.exception("bind-auth-code 失败")
            # 申请码失败：清掉临时态，回到方式选择页（reauth 回到 reauth，新建回到 user）
            self._client = None
            self._bind_code = None
            self._bind_url = ""
            self._tmp_device_id = None
            return self.async_show_form(
                step_id="reauth" if self._reauth_entry is not None else "user",
                errors={"base": "bind_failed"},
                data_schema=vol.Schema(
                    {
                        vol.Required("mode"): vol.In(
                            {
                                MODE_BIND: "智己汽车App内扫码（推荐，独立会话）",
                                MODE_PHONE: "手机号 + 短信验证码登录",
                                MODE_TOKEN: "手动粘贴 Token",
                            }
                        )
                    }
                ),
            )
        return await self._bind_wait_form(int(data.get("effectiveDuration") or 180))

    async def _bind_wait_form(self, duration: int, errors: dict | None = None, refresh: bool = False):
        qr = await self._qr_placeholders()
        # 二维码由 QrCodeSelector 内联渲染，绑定链接仅作文本兜底；两者都不落盘。
        schema: dict = {
            vol.Optional("qr_code"): self._qr_selector(),
            **self._back_field(),
        }
        return self.async_show_form(
            step_id="bind_wait",
            errors=errors or {},
            data_schema=vol.Schema(schema),
            description_placeholders={
                **qr,
                "duration": str(duration),
            },
        )

    async def _refresh_or_wait(self):
        """申请新绑定码并重绘二维码，返回刷新后的表单；失败则回退到等待表单。"""
        try:
            data = await self.hass.async_add_executor_job(self._issue_bind)
            duration = int(data.get("effectiveDuration") or 180)
            return await self._bind_wait_form(duration, errors={"base": "code_refreshed"})
        except Exception:
            _LOGGER.debug("刷新绑定码失败", exc_info=True)
            return await self._bind_wait_form(180, errors={"base": "waiting"})

    async def async_step_bind_wait(self, user_input=None) -> FlowResult:
        age = time.monotonic() - self._bind_created_at if self._bind_created_at else 10**9

        # 每次进入等待页（首次打开/刷新页面），若码已过有效窗口就换新码：
        # 这样用户扫到的永远是新码，而不是 HA 重启时生成的旧码。
        if user_input is None:
            if age >= 150:
                return await self._refresh_or_wait()
            return await self._bind_wait_form(180)

        # 用户勾了「返回」：丢弃本次绑定码，回到方式选择页
        if user_input.get("go_back"):
            return await self._back_to_choice()

        # 用户点了「提交」：先看码状态，失效就换新码，成功才写 token
        try:
            state = await self.hass.async_add_executor_job(
                self._client.check_bind_state, self._bind_code
            )
        except Exception:
            state = ""
        if state == "INVALID":
            return await self._refresh_or_wait()
        if state != "SUCCESS":
            # 仍在等待用户在 App 里确认
            if age >= 150:
                return await self._refresh_or_wait()
            return await self._bind_wait_form(180, errors={"base": "waiting"})

        try:
            r = await self.hass.async_add_executor_job(
                self._client.try_finish_bind, self._bind_code
            )
        except IMCloudError:
            r = None
        if not r:
            return await self._refresh_or_wait()
        result = r.get("result") or {}
        vin_hint = result.get("vin") or ""
        new_token = r.get("token")

        if self._reauth_entry is not None:
            # reauth 扫码：临时 ID 已承接扫码账号并换出 new_token。
            # 判账号：新 token 能否访问原条目的车（账号一致才有权）。
            account_ok = await self._reauth_account_ok(new_token)
            if not account_ok:
                # 账号不对：用错误账号的 token 删掉本次临时 ID，避免污染/残留，报错。
                # only_self=True：错误账号解不了本账号的历史登记项（会回 22081），
                # 不能顺手销账，否则真正的残留会被从登记簿里抹掉。
                await self.hass.async_add_executor_job(
                    self._cleanup_tmp_device, new_token, True
                )
                return await self._bind_wait_form(180, errors={"base": "account_mismatch"})
            # 账号对：用新 token + 老 deviceId 重绑（让老 ID 恢复续期能力），
            # 再删临时 ID，最后原地更新（device_id/vin 全部保留，实体 ID 不变）。
            rebound = await self.hass.async_add_executor_job(
                self._rebind_old_device, new_token
            )
            if not rebound:
                await self.hass.async_add_executor_job(
                    self._cleanup_tmp_device, new_token
                )
                return await self._bind_wait_form(180, errors={"base": "rebind_failed"})
            await self.hass.async_add_executor_job(
                self._cleanup_tmp_device, new_token
            )
            return await self._finish_reauth(new_token)

        return await self._bind_load_vehicles(new_token, vin_hint)

    async def _bind_load_vehicles(self, token: str, vin_hint: str) -> FlowResult:
        """扫码完成：拿车库列表，进入多选（当前 client 已带 token）。"""
        self._pending_entry = {
            "token": token,
            "account_id": self._client.account_id,
            "device_id": self._device_id,
            "scan_interval": DEFAULT_SCAN_INTERVAL,
        }
        return await self._async_load_vehicles(token, preferred_vin=vin_hint)

    # ---------- 方式 C：手机号 + 短信验证码 ----------
    async def async_step_phone(self, user_input=None) -> FlowResult:
        """第一步：填手机号，发送短信验证码。"""
        errors = {}
        if user_input is not None:
            if user_input.get("go_back"):
                return await self._back_to_choice()
            phone = (user_input.get("phone") or "").strip()
            if not phone.isdigit() or len(phone) != 11:
                errors["base"] = "invalid_phone"
            else:
                self._login_phone = phone
                self._prepare_device_id()  # 与手表通道统一：reauth 复用 / 新建随机
                self._login_client = IMCloudClient(device_id=self._device_id)
                # 先尝试直接发短信（无需图形验证码）；云端要求人机验证时转 captcha 步骤
                try:
                    r = await self.hass.async_add_executor_job(
                        self._login_client.h5_sms_send, phone, "", ""
                    )
                    self._sms_state = r.get("smsStateCode") or ""
                    self._sms_sent_at = time.monotonic()
                    return await self.async_step_phone_code()
                except IMCloudError as e:
                    if e.code == "20009" or "图形验证码" in e.message:
                        # 需要人机验证：取图形验证码展示
                        try:
                            cap = await self.hass.async_add_executor_job(
                                self._login_client.h5_get_captcha
                            )
                            self._captcha_state = cap["state"]
                            self._captcha_png = cap["png_b64"]
                            return await self.async_step_phone_captcha()
                        except Exception as ce:
                            _LOGGER.debug("取图形验证码失败: %s", ce)
                            errors["base"] = "captcha_failed"
                    else:
                        errors["base"] = "sms_send_failed"
                except Exception as e:
                    _LOGGER.debug("发送短信失败: %s", e)
                    errors["base"] = "sms_send_failed"
        return self.async_show_form(
            step_id="phone",
            errors=errors,
            data_schema=vol.Schema(
                {
                    # 非必填：勾「返回」时不应被必填校验拦住，号码合法性在代码里校验
                    vol.Optional("phone", default=self._login_phone or ""): str,
                    **self._back_field(),
                }
            ),
        )

    async def async_step_phone_captcha(self, user_input=None) -> FlowResult:
        """可选：图形验证码（云端触发人机验证时）。展示图片 + 输入框。"""
        errors = {}
        if user_input is not None:
            if user_input.get("go_back"):
                return await self._back_to_choice()
            cap_code = (user_input.get("captcha") or "").strip()
            if not cap_code:
                errors["base"] = "captcha_required"
            else:
                try:
                    r = await self.hass.async_add_executor_job(
                        self._login_client.h5_sms_send,
                        self._login_phone, self._captcha_state or "", cap_code,
                    )
                    self._sms_state = r.get("smsStateCode") or ""
                    self._sms_sent_at = time.monotonic()
                    return await self.async_step_phone_code()
                except IMCloudError as e:
                    errors["base"] = "captcha_wrong"
                except Exception as e:
                    _LOGGER.debug("带验证码发短信失败: %s", e)
                    errors["base"] = "sms_send_failed"
        # 验证码图片只存内存，通过带签名的鉴权 view 提供（绝不写入免登录的 /local）。
        img_url = ""
        try:
            png = _b64.b64decode(self._captcha_png or "")
            if png:
                token = _secrets.token_hex(16)
                self._captcha_token = token
                store_captcha(self.hass, token, png)
                signed = http_auth.async_sign_path(
                    self.hass,
                    CAPTCHA_VIEW_PATH.format(token=token),
                    timedelta(minutes=10),
                    use_content_user=True,
                )
                img_url = signed
        except Exception as e:
            _LOGGER.debug("准备验证码图片失败: %s", e)
        return self.async_show_form(
            step_id="phone_captcha",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional("captcha", default=""): str,
                    **self._back_field(),
                }
            ),
            description_placeholders={"captcha_url": img_url},
        )

    async def async_step_phone_code(self, user_input=None) -> FlowResult:
        """第二步：填短信验证码 → 登录拿 token → 车库多选。"""
        errors = {}
        if user_input is not None:
            if user_input.get("go_back"):
                return await self._back_to_choice()
            code = (user_input.get("sms_code") or "").strip()
            if not code:
                errors["base"] = "sms_code_required"
            else:
                try:
                    r = await self.hass.async_add_executor_job(
                        self._login_client.h5_sms_login,
                        self._login_phone, code, self._sms_state or "",
                    )
                except IMCloudError as e:
                    errors["base"] = "login_failed"
                except Exception as e:
                    _LOGGER.debug("短信登录失败: %s", e)
                    errors["base"] = "login_failed"
                else:
                    token = r.get("token") or ""
                    # reauth：手机号登录后立即用新 token 校验账号是否与原条目一致
                    # （前面拦截，账号不对不碰老 deviceId）。手机号登录不产生临时 ID。
                    if self._reauth_entry is not None:
                        if not await self._reauth_account_ok(token):
                            errors["base"] = "account_mismatch"
                        else:
                            rebound = await self.hass.async_add_executor_job(
                                self._rebind_old_device, token
                            )
                            if not rebound:
                                errors["base"] = "rebind_failed"
                            else:
                                return await self._finish_reauth(token)
                    else:
                        self._pending_entry = {
                            "token": token,
                            "account_id": r.get("superId") or r.get("accountId") or None,
                            "device_id": self._prepare_device_id(),
                            "scan_interval": DEFAULT_SCAN_INTERVAL,
                            # 手机号 token 与扫码 token 等价，但随机 deviceId 未绑定云端会 22081；
                            # 用复刻的 BindWatchRequest 自绑定后才具备自动续期能力。
                            "need_bind": True,
                        }
                        return await self._async_load_vehicles(token)
        return self.async_show_form(
            step_id="phone_code",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional("sms_code", default=""): str,
                    **self._back_field(),
                }
            ),
            description_placeholders={"phone": self._login_phone or ""},
        )

    # ---------- 方式 B：手动 token ----------
    async def async_step_token(self, user_input=None) -> FlowResult:
        """手动粘贴账号 token：token 即账号凭证，凭它自动反查账号信息。

        三种 token（扫码 / 手机号 / 手动）等价，所以手动 token 也能像另外两种
        一样拿到 accountId/superId，不再让用户手填 account_id。
        保留 VIN 输入框仅作为车库拉取失败时的兜底（见 _async_load_vehicles）。
        """
        errors = {}
        if user_input is not None:
            if user_input.get("go_back"):
                return await self._back_to_choice()
            token = (user_input.get("token") or "").strip()
            vin = (user_input.get("vin") or "").strip().upper()
            ok = False
            if not token:
                errors["base"] = "token_required"
            elif not vin:
                errors["base"] = "vin_required"
            else:
                ok = await self._verify(token, vin)
            if ok is True:
                # reauth：手动 token 已能访问所填 VIN，再校验账号是否与原条目一致
                # （前面拦截，账号不对不碰老 deviceId）。手动 token 不产生临时 ID。
                if self._reauth_entry is not None:
                    if not await self._reauth_account_ok(token):
                        errors["base"] = "account_mismatch"
                    else:
                        rebound = await self.hass.async_add_executor_job(
                            self._rebind_old_device, token
                        )
                        if not rebound:
                            errors["base"] = "rebind_failed"
                        else:
                            return await self._finish_reauth(token)
                else:
                    # 凭 token 反查账号信息（不需要用户手填，三种 token 等价通用）
                    info = await self.hass.async_add_executor_job(
                        self._token_account_info, token
                    )
                    account_id = info.get("accountId") or info.get("superId") or None
                    _LOGGER.debug(
                        "手动 token 反查账号信息: accountId=%s superId=%s",
                        info.get("accountId") or "", info.get("superId") or "",
                    )
                    self._pending_entry = {
                        "token": token,
                        "account_id": account_id,
                        "vin": vin,
                        # 与手表通道统一：reauth 复用原 deviceId、新建随机生成；
                        # 绝不能写死公共 deviceId（会跨账号串号）。
                        "device_id": self._prepare_device_id(),
                        "scan_interval": user_input.get("scan_interval", DEFAULT_SCAN_INTERVAL),
                        # 手动 token 分支同样用自绑定让 deviceId 可续期。
                        "need_bind": True,
                    }
                    return await self._async_load_vehicles(token, preferred_vin=vin)
            elif not errors.get("base"):
                errors["base"] = "auth_failed" if ok == RC_INVALID_TOKEN else "connect_failed"
        return self.async_show_form(
            step_id="token",
            errors=errors,
            data_schema=vol.Schema(
                {
                    # 非必填：勾「返回」时不被必填校验拦住，空值在代码里提示
                    # token 是账号凭据：用 PASSWORD 输入框，不预填、回显为掩码
                    vol.Optional("token"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional("vin", default=self._reauth_vin): str,
                    vol.Optional("scan_interval", default=DEFAULT_SCAN_INTERVAL): int,
                    **self._back_field(),
                }
            ),
        )

    def _token_account_info(self, token: str) -> dict:
        """用账号 token 反查账号信息（在 executor 里跑，避免阻塞事件循环）。"""
        try:
            return IMCloudClient(token=token).get_account_info()
        except Exception:
            _LOGGER.debug("手动 token 反查账号信息失败", exc_info=True)
            return {}

    async def _finish_with_vin(self, token, account_id, vin_hint) -> FlowResult:
        self._vin = vin_hint or ""
        return self.async_show_form(
            step_id="bind_vin",
            data_schema=vol.Schema(
                {
                    vol.Required("vin", default=self._vin): str,
                    vol.Optional("scan_interval", default=DEFAULT_SCAN_INTERVAL): int,
                }
            ),
            description_placeholders={"account_id": str(account_id or "")},
        )

    async def async_step_bind_vin(self, user_input=None) -> FlowResult:
        vin = user_input["vin"].strip().upper()
        ok = await self._verify(self._client.token, vin)
        if ok is not True:
            return self.async_show_form(
                step_id="bind_vin",
                errors={"base": "auth_failed" if ok == RC_INVALID_TOKEN else "connect_failed"},
                data_schema=vol.Schema(
                    {vol.Required("vin", default=vin): str,
                     vol.Optional("scan_interval", default=DEFAULT_SCAN_INTERVAL): int}
                ),
                description_placeholders={"account_id": str(self._client.account_id or "")},
            )
        self._pending_entry = {
            "token": self._client.token,
            "account_id": self._client.account_id,
            "vin": vin,
            "device_id": self._device_id,
            "scan_interval": user_input.get("scan_interval", DEFAULT_SCAN_INTERVAL),
        }
        return await self.async_step_local()

    async def _verify(self, token, vin) -> Any:
        """返回 True / 失效码 / False."""

        def _check():
            c = IMCloudClient(token=token, vin=vin)
            try:
                c.get_status(vin)
                return True
            except IMCloudError as e:
                return e.code
            except Exception:
                return False

        return await self.hass.async_add_executor_job(_check)

    # ---------- 车库多选（三种登录方式统一入口） ----------
    async def _async_load_vehicles(self, token: str, preferred_vin: str = "") -> FlowResult:
        """用 token 拉账号车库，进入多选步骤。

        拉取失败时降级：用 preferred_vin（手动填的 VIN）构造单车列表，不阻断配置。
        """
        self._vehicles = []
        dev_id = (self._pending_entry or {}).get("device_id")
        try:
            client = IMCloudClient(token=token, device_id=dev_id)
            # 手机号/手动 token 分支：随机 deviceId 未绑定云端，先用复刻的
            # BindWatchRequest 自绑定（env=prod + 6 字段），使其具备自动续期能力。
            # 扫码分支不带 need_bind（其 deviceId 已由原厂 App 绑定）。
            if (self._pending_entry or {}).get("need_bind"):
                ok = await self.hass.async_add_executor_job(client.self_bind_device)
                if not ok:
                    _LOGGER.warning("deviceId 自绑定未生效，续期可能失败: %s", _mask_credential(dev_id))
            self._vehicles = await self.hass.async_add_executor_job(client.get_vehicle_list)
        except Exception as e:
            _LOGGER.debug("拉车库失败: %s", e)
        if not self._vehicles and preferred_vin:
            self._vehicles = [{
                "vin": preferred_vin.upper(), "name": "", "plate": "",
                "model": "", "brand": "", "color": "", "role": "", "raw": {},
            }]
        if not self._vehicles:
            # 完全拿不到车：回退到老的单 VIN 手填流程
            return await self.async_step_local()
        return await self.async_step_select_vehicles()

    async def async_step_select_vehicles(self, user_input=None) -> FlowResult:
        """勾选本条目要管理的车辆（可多选）。"""
        errors = {}
        options = [
            SelectOptionDict(
                value=v["vin"],
                label=(f"{v['name'] or '智己'} {v['plate']}" if v.get("plate") else v["vin"])
                + f"  ({v['vin'][-6:]})",
            )
            for v in self._vehicles
        ]
        defaults = [v["vin"] for v in self._vehicles]  # 默认全选
        if user_input is not None:
            selected = list(user_input.get("vehicles") or [])
            if not selected:
                errors["base"] = "no_vehicle_selected"
            else:
                by_vin = {v["vin"]: v for v in self._vehicles}
                chosen = [by_vin[vin] for vin in selected if vin in by_vin]
                pending = dict(self._pending_entry or {})
                pending["vins"] = [v["vin"] for v in chosen]
                pending["vin"] = chosen[0]["vin"]  # 兼容单 VIN 路径
                pending["vehicles"] = [
                    {k: v.get(k) for k in ("vin", "name", "plate", "model", "brand", "color", "role")}
                    for v in chosen
                ]
                self._pending_entry = pending
                return await self.async_step_local()
        return self.async_show_form(
            step_id="select_vehicles",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("vehicles", default=defaults): SelectSelector(
                        SelectSelectorConfig(
                            options=options, multiple=True, mode=SelectSelectorMode.LIST
                        )
                    )
                }
            ),
            description_placeholders={"count": str(len(self._vehicles))},
        )

    # ---------- 局域网车机发现 / 绑定 ----------
    async def async_step_local(self, user_input=None) -> FlowResult:
        """发现局域网车机，可填多个候选 IP（空格或逗号分隔）。

        留空 = 只用内置兜底（immotors.lan / 192.168.100.1）+ 云端备份。
        集成会逐个探测每个 IP 的 VIN，动态分配给对应车辆。
        """
        pending = self._pending_entry or {}
        cars = await async_discover_cars(self.hass)
        default_host = cars[0] if cars else ""
        found_text = "、".join(cars) if cars else "未自动发现（可手工填写车机 IP）"
        vins = pending.get("vins") or []
        multi = len(vins) > 1
        primary_vin = (vins[0] if vins else pending.get("vin") or "").upper()
        default_hosts = pending.get("mqtt_hosts") or (
            [pending["mqtt_host"]] if pending.get("mqtt_host") else ([default_host] if default_host else [])
        )
        default_hosts_text = ", ".join(_parse_hosts(default_hosts))

        if user_input is not None:
            hosts = _parse_hosts(user_input.get("mqtt_hosts"))
            if multi:
                data = {**pending, "vin": primary_vin, "mqtt_hosts": hosts,
                        "mqtt_host": hosts[0] if hosts else None}
                title = f"智己 {len(vins)} 辆车"
            else:
                vin = (user_input.get("vin") or pending.get("vin") or "").strip().upper()
                data = {**pending, "vin": vin, "mqtt_hosts": hosts,
                        "mqtt_host": hosts[0] if hosts else None,
                        "vins": [vin] if vin else [], "vehicles": pending.get("vehicles") or []}
                if vin and vin != pending.get("vin"):
                    ok = await self._verify(pending.get("token"), vin)
                    if ok is not True:
                        return self.async_show_form(
                            step_id="local",
                            errors={"base": "auth_failed" if ok == RC_INVALID_TOKEN else "connect_failed"},
                            data_schema=vol.Schema(
                                {
                                    vol.Required("vin", default=vin): str,
                                    vol.Optional("mqtt_hosts", default=", ".join(hosts)): str,
                                }
                            ),
                            description_placeholders={
                                "vin_hint": pending.get("vin") or "",
                                "found": found_text,
                                "count": str(len(cars)),
                            },
                        )
                title = f"智己 {vin[-6:]}" if vin else "智己汽车"
            return self.async_create_entry(title=title, data=data)

        schema = (
            vol.Schema({vol.Optional("mqtt_hosts", default=default_hosts_text): str})
            if multi
            else vol.Schema(
                {
                    vol.Required("vin", default=pending.get("vin") or ""): str,
                    vol.Optional("mqtt_hosts", default=default_hosts_text): str,
                }
            )
        )
        return self.async_show_form(
            step_id="local",
            data_schema=schema,
            description_placeholders={
                "vin_hint": primary_vin or "",
                "found": found_text,
                "count": str(len(cars)),
            },
        )

    # ---------- reauth ----------
    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ZhijiOptionsFlow(config_entry)


class ZhijiOptionsFlow(config_entries.OptionsFlow):
    """三步选项流程：选设备 → 选实体 → 重命名（可留空用默认名）."""

    def __init__(self, entry):
        self.entry = entry
        self._selected_devices: list[str] = []
        self._selected_entities: list[str] = []
        self._pending_data: dict = {}

    def _devices_of_entities(self, entity_ids: list[str]) -> list[str]:
        """反查实体所属的 ESPHome 设备 id（用于预勾选）."""
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(self.hass)
        out = []
        for eid in entity_ids:
            ent = reg.async_get(eid)
            if ent and ent.device_id and ent.device_id not in out:
                out.append(ent.device_id)
        return out

    async def async_step_init(self, user_input=None):
        existing = normalize_esphome_entities(self.entry.data.get("esphome_entities"))
        if user_input is not None:
            self._selected_devices = list(user_input.get("esphome_devices") or [])
            hosts = _parse_hosts(user_input.get("mqtt_hosts"))
            # token 是凭据：表单不预填；留空表示沿用原 token
            new_token = (user_input.get("token") or "").strip()
            self._pending_data = {
                **self.entry.data,
                "token": new_token or self.entry.data.get("token", ""),
                "scan_interval": user_input["scan_interval"],
                "mqtt_hosts": hosts,
                "mqtt_host": hosts[0] if hosts else None,
            }
            if not self._selected_devices:
                # 不接 ESPHome：清空代理并直接保存
                return await self._finish({**self._pending_data, "esphome_entities": {}})
            return await self.async_step_entities()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    # 不预填凭据；留空表示沿用已保存的 token
                    vol.Optional("token"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(
                        "scan_interval",
                        default=self.entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL),
                    ): int,
                    vol.Optional(
                        "mqtt_hosts",
                        default=", ".join(
                            _parse_hosts(
                                self.entry.options.get("mqtt_hosts")
                                or self.entry.data.get("mqtt_hosts")
                                or ([self.entry.data["mqtt_host"]] if self.entry.data.get("mqtt_host") else [])
                            )
                        ),
                    ): str,
                    vol.Required(
                        "esphome_devices",
                        default=self._devices_of_entities(list(existing)),
                    ): DeviceSelector(
                        DeviceFilterSelectorConfig(integration="esphome", multiple=True)
                    ),
                }
            ),
        )

    def _entities_of_devices(self, device_ids: list[str]) -> list[str]:
        """列出所选 ESPHome 设备下、支持代理域的全部实体（按注册表顺序）."""
        if not device_ids:
            return []
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(self.hass)
        ids = set(device_ids)
        out = []
        for ent in list(reg.entities.values()):
            if (
                ent.platform == "esphome"
                and ent.device_id in ids
                and ent.entity_id.split(".")[0] in PROXY_DOMAINS
                and not ent.disabled_by
            ):
                out.append(ent.entity_id)
        return out

    def _entity_label(self, entity_id: str) -> str:
        """实体选项标签：注册表原名 > 状态 friendly_name > entity_id."""
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(self.hass)
        ent = reg.async_get(entity_id)
        if ent and (ent.name or ent.original_name):
            return ent.name or ent.original_name or ""
        st = self.hass.states.get(entity_id)
        if st:
            return st.attributes.get("friendly_name") or entity_id
        return entity_id

    async def async_step_entities(self, user_input=None):
        if user_input is not None:
            self._selected_entities = list(user_input.get("esphome_entities") or [])
            if not self._selected_entities:
                return await self._finish({**self._pending_data, "esphome_entities": {}})
            return await self.async_step_rename()
        candidates = self._entities_of_devices(self._selected_devices)
        existing = normalize_esphome_entities(self.entry.data.get("esphome_entities"))
        defaults = [eid for eid in candidates if eid in existing]
        options = [
            SelectOptionDict(
                value=eid,
                label=f"[{eid.split('.')[0]}] {self._entity_label(eid)}",
            )
            for eid in candidates
        ]
        return self.async_show_form(
            step_id="entities",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "esphome_entities", default=defaults
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            description_placeholders={"count": str(len(candidates))},
        )

    async def async_step_rename(self, user_input=None):
        existing = normalize_esphome_entities(self.entry.data.get("esphome_entities"))
        if user_input is not None:
            mapping = {
                src: (user_input.get(src) or "").strip()
                for src in self._selected_entities
            }
            return await self._finish({**self._pending_data, "esphome_entities": mapping})
        schema = {
            vol.Required(src, default=existing.get(src) or ""): str
            for src in self._selected_entities
        }
        return self.async_show_form(
            step_id="rename",
            data_schema=vol.Schema(schema),
            description_placeholders={"count": str(len(self._selected_entities))},
        )

    async def _finish(self, data: dict):
        """一次性更新 entry（只触发一次 reload），结束流程."""
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        return self.async_create_entry(title="", data={})
