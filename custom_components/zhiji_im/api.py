"""IM 智己云 API 客户端（签名 1:1 复刻自手表 RPK sign.js/api.js）."""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import logging
import secrets as _secrets
import time
import urllib.parse
from typing import Any

import requests

from .const import (
    APP_KEY,
    APP_SECRET,
    BASE_URL,
    BIND_BRAND,
    BIND_ENV,
    BIND_MODEL,
    BRAND,
    DEVICE_TYPE,
    MODEL,
    OTA_RELEASE_BASE,
    OTA_RELEASE_PATH,
    PATH_AUTH,
    PATH_BIND,
    PATH_BIND_AUTH_CODE,
    PATH_BIND_RESULT,
    PATH_OTA_OPERATE,
    PATH_OTA_VERSION,
    PATH_OTA_VERSION_V4,
    PATH_UNBIND,
    PHONE_KEY,
    PHONE_SECRET,
    TMP_BIND_BRAND,
    TMP_BIND_MODEL,
    RC_NET_TIMEOUT,
    RC_OK,
    VERSION_CODE,
    VERSION_NUMBER,
)

_LOGGER = logging.getLogger(__name__)


def _mask_credential(value: object) -> str:
    """脱敏凭据类标识（deviceId 可当凭据用，日志里不能出现完整值）。"""
    text = str(value or "")
    if len(text) <= 8:
        return "***"
    return f"{text[:4]}…{text[-4:]}"


def encode_sign(s: str) -> str:
    return (
        urllib.parse.quote(s, safe="")
        .replace("!", "%21")
        .replace("*", "%2A")
        .replace("(", "%28")
        .replace(")", "%29")
        .replace("'", "%27")
    )


def make_nonce(ts: str) -> str:
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    return ts + "@" + "".join(_secrets.choice(chars) for _ in range(15))


def sort_keys_json(obj: dict) -> str:
    return json.dumps(
        {k: obj[k] for k in sorted(obj.keys())},
        ensure_ascii=False,
        separators=(",", ":"),
    )


class IMCloudError(Exception):
    """云接口业务错误."""

    def __init__(self, code: str, message: str):
        self.code = str(code)
        self.message = message
        super().__init__(f"{code}: {message}")

    @property
    def is_auth(self) -> bool:
        return self.code in ("22061", "401")

    @property
    def is_pending(self) -> bool:
        """22185: TBox 深睡时指令排队/延迟执行，不算失败."""
        return self.code == RC_NET_TIMEOUT


class IMCloudClient:
    """智己云客户端。线程安全（在 executor 中调用）。"""

    def __init__(
        self,
        token: str | None = None,
        account_id: str | None = None,
        vin: str | None = None,
        device_id: str | None = None,
    ):
        self.token = token
        self.account_id = account_id
        self.vin = vin
        # device_id 由配置条目提供；缺失时随机生成，避免多账号共用同一 ID 造成串号
        self.device_id = device_id or _secrets.token_hex(16)
        self.session = requests.Session()
        # 行程/能耗聚合缓存（planet H5 通道，数据按天变化，无需每次轮询都全量拉）
        self._journey_cache: dict = {}
        self._journey_ts = 0.0
        self._day_cache: dict = {}
        self._trip_cache: dict = {}
        self._monthly_cache: dict = {}
        self._monthly_ts = 0.0

    # ---------- 签名与请求 ----------
    def _build_request(
        self,
        method: str,
        path: str,
        query: dict | None = None,
        body=None,
        token: str | None = None,
        app_key: str = APP_KEY,
        app_secret: str = APP_SECRET,
    ) -> dict:
        method = (method or "GET").upper()
        query = query or {}
        qs = ""
        for k in sorted(query.keys()):
            v = query[k]
            if v is not None and v != "":
                qs += ("&" if qs else "") + k + "=" + urllib.parse.quote(str(v), safe="")
        ts = str(int(time.time() * 1000))
        nonce = make_nonce(ts)
        sign_headers = {"x-app-key": app_key, "x-nonce": nonce, "x-timestamp": ts}
        sign_str = method + "&" + path
        for k in sorted(sign_headers.keys()):
            sign_str += "&" + k + "=" + sign_headers[k]
        if qs:
            sign_str += "&" + qs
        body_str = ""
        if body is not None:
            body_str = body if isinstance(body, str) else sort_keys_json(body)
            sign_str += "&" + body_str
        signature = base64.b64encode(
            hmac.new(
                app_secret.encode(), encode_sign(sign_str).encode(), hashlib.sha256
            ).digest()
        ).decode()
        header = {
            "x-app-key": app_key,
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": signature,
            "versionType": DEVICE_TYPE,
            "x-transaction-id": make_nonce(ts),
            "deviceType": DEVICE_TYPE,
            "deviceId": self.device_id,
            "versionNumber": VERSION_NUMBER,
            "versionCode": str(VERSION_CODE),
            "x-brand": BRAND,
            "x-machine-model": MODEL,
            "x-system-version": "sdkApiVersion=7;osFullName=Vela JS",
            "Content-Type": "application/json;charset=utf-8",
        }
        tk = token or self.token
        if tk:
            header["Authorization"] = "Bearer " + tk
        url = BASE_URL + path + (("?" + qs) if qs else "")
        return {"url": url, "header": header, "method": method, "body": body_str}

    def _do(self, req: dict, timeout: float = 15) -> dict:
        if req["method"] == "GET":
            r = self.session.get(req["url"], headers=req["header"], timeout=timeout)
        else:
            r = self.session.post(
                req["url"], headers=req["header"], data=req["body"].encode(), timeout=timeout
            )
        if r.status_code == 401:
            raise IMCloudError("401", "HTTP 401 未授权")
        try:
            data = r.json()
        except Exception as e:
            raise IMCloudError("HTTP", f"非JSON响应[{r.status_code}]: {r.text[:120]}") from e
        code = str(data.get("resultCode") or data.get("code") or "")
        msg = str(data.get("message") or "")
        if code not in (RC_OK, "0") and "success" not in msg.lower():
            raise IMCloudError(code, msg)
        return data

    # ---------- 手表绑定登录 ----------
    def bind_auth_code(self) -> dict:
        req = self._build_request("GET", PATH_BIND_AUTH_CODE, query={"deviceid": self.device_id})
        return self._do(req).get("data") or {}

    def bind_device(self, bind_code: str, brand: str | None = None, model: str | None = None) -> dict:
        """复刻官方主 App 的 BindWatchRequest 确认绑定（2026-12-07 逆向实测通过）。

        完整 6 字段（逆向自官方主 App 脱壳 dex 的
        com.immotors.vehicle.bean.BindWatchRequest）：
          bindAuthCode / deviceId / deviceType / env / brand / model
        env 实测必须为 "prod"，否则授权码立刻失效(22080)。
        绑定成功后该 deviceId 即进入云端 watchList，可直接用于 authentication 续期，
        无需原厂 App 扫码 —— 这正是手机号/手动 token 登录分支自动绑定的关键。

        brand/model 默认 HomeAssistant（早期版本误拼为 HomeAssisrant，云端只原样存储）；reauth 临时 ID 可传入
        TMP_BIND_BRAND/TMP_BIND_MODEL 便于云端残留识别。
        """
        body = {
            "bindAuthCode": bind_code,
            "deviceId": self.device_id,
            "deviceType": DEVICE_TYPE,
            "env": BIND_ENV,
            # 与手表通道二维码、云端已有 HA 设备一致；签名 header 的
            # x-brand/x-machine-model 仍用 BRAND/MODEL(Xiaomi/Watch S4)，互不影响。
            "brand": brand or BIND_BRAND,
            "model": model or BIND_MODEL,
        }
        req = self._build_request("POST", PATH_BIND, body=body)
        return self._do(req).get("data") or {}

    def unbind_device(self, device_id: str | None = None) -> dict:
        """解绑一个 deviceId（reauth 清理临时 ID / 换绑前清旧 ID 用）。

        实测：有效 token 只能解绑属于本账号的 deviceId；解绑别人的 ID 返回 22081。
        """
        did = device_id or self.device_id
        req = self._build_request("POST", PATH_UNBIND, body={"deviceId": did})
        return self._do(req).get("data") or {}

    def self_bind_device(self, brand: str | None = None, model: str | None = None) -> bool:
        """一条龙自绑定：申请绑定码 → 调 bind 确认 → 用 authentication 验证 deviceId 已生效。

        用于手机号/手动 token 登录：拿到等价 token 后，把随机生成的新 deviceId
        直接绑到账号下，从而具备自动续期能力（解决 22081 未绑定问题）。
        返回 True 表示 deviceId 已可在云端续期。
        brand/model 可选：reauth 临时 ID 传 HA-TmpBind 便于残留识别。
        """
        try:
            data = self.bind_auth_code()
            code = data.get("bindAuthCode") or data.get("code")
            if not code:
                _LOGGER.warning("self_bind: 未拿到 bindAuthCode: %s", data)
                return False
            self.bind_device(code, brand=brand, model=model)
            # 验证：authentication 能换回 token 即说明 deviceId 已注册
            token = self.renew_token()
            ok = bool(token)
            _LOGGER.info("self_bind: deviceId=%s 绑定%s", _mask_credential(self.device_id), "成功" if ok else "未生效")
            return ok
        except IMCloudError as e:
            _LOGGER.warning("self_bind 失败: %s", e)
            return False
        except Exception as e:  # noqa: BLE001
            _LOGGER.exception("self_bind 异常")
            return False

    def poll_bind_result(self, bind_code: str) -> dict:
        req = self._build_request(
            "GET", PATH_BIND_RESULT, query={"bindAuthCode": bind_code}
        )
        return self._do(req).get("data") or {}

    def authenticate(self) -> dict:
        req = self._build_request("POST", PATH_AUTH, body={"deviceid": self.device_id})
        return self._do(req).get("data") or {}

    def renew_token(self) -> str | None:
        """手表通道自动续期：用已绑定的 deviceId 调 authentication 换回 token。

        发布安全：deviceId 是每个 HA 配置实例随机生成、绑定后固定的，账号之间互不干扰。
        不需要 refreshToken（那是官方 App 短信登录会话的东西），也不需要重新扫码。
        deviceId 未绑定时云端返回 22081，由调用方转入 reauth 扫码。
        """
        req = self._build_request("POST", PATH_AUTH, body={"deviceid": self.device_id})
        data = self._do(req).get("data") or {}
        token = data.get("accessToken") or data.get("token") or ""
        if token:
            self.token = token
            self.account_id = data.get("accountId") or self.account_id
        return token or None

    def check_bind_state(self, bind_code: str) -> str:
        """轮询一次绑定码状态：WAITING / SUCCESS / INVALID(已过期或已刷新)."""
        try:
            d = self.poll_bind_result(bind_code)
        except IMCloudError as e:
            if "失效" in str(e) or "刷新" in str(e) or str(getattr(e, "code", "")) == "INVALID":
                return "INVALID"
            return "WAITING"
        inner = d if isinstance(d, dict) else {}
        return str(
            inner.get("code")
            or inner.get("status")
            or inner.get("resultCode")
            or ""
        ).upper()

    def try_finish_bind(self, bind_code: str) -> dict | None:
        """轮询一次绑定结果；成功则写入 token 并返回登录数据。"""
        d = self.poll_bind_result(bind_code)
        inner = d if isinstance(d, dict) else {}
        state = str(
            inner.get("code")
            or inner.get("status")
            or inner.get("resultCode")
            or ""
        ).upper()
        result = inner.get("result") or {}
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:
                result = {}
        token = (
            result.get("accessToken")
            or inner.get("accessToken")
            or ""
        )
        if token and state != "WAITING":
            self.token = token
            self.account_id = result.get("accountId") or inner.get("accountId")
            return {"token": token, "result": result, "state": state}
        if state == "SUCCESS" and not token:
            lr = self.authenticate()
            tk = lr.get("accessToken") or lr.get("token")
            if tk:
                self.token = tk
                self.account_id = lr.get("accountId")
                return {"token": tk, "result": lr, "state": "SUCCESS"}
        return None

    # ---------- 状态 ----------
    def get_status(self, vin: str) -> dict:
        """v6 全量车况（含 ac/fridge/sentry/period/里程统计）。

        2026-12-01 官方 App 抓包确认：该端点当前必须走 android 通道，且 query
        按 URL 原始顺序参与签名（不能排序）。同一 token 用 smartwatch 签名会
        返回 22064/22061，用下面这个组合实测 200 success。
        """
        path = "/api/vus/v6/tab/vehicle"
        pairs = [
            ("sourceCode", "APP"),
            ("vin", vin),
            ("tabType", "VEHICLE"),
            ("terminal", "phone"),
        ]
        qs = "&".join(
            k + "=" + urllib.parse.quote(str(v), safe="") for k, v in pairs
        )
        ts = str(int(time.time() * 1000))
        nonce = make_nonce(ts)
        sign_str = (
            "GET&" + path + "&x-app-key=android&x-nonce=" + nonce
            + "&x-timestamp=" + ts + "&" + qs
        )
        signature = base64.b64encode(
            hmac.new(
                PHONE_SECRET.encode(), encode_sign(sign_str).encode(), hashlib.sha256
            ).digest()
        ).decode()
        header = {
            "Authorization": "Bearer " + (self.token or ""),
            "x-app-key": "android",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": signature,
            "versionType": "ANDROID",
            "x-transaction-id": make_nonce(ts),
            "deviceType": "android",
            "deviceId": self.device_id,
            "x-device-id": "bad7c0d0578d3d8c",
            "versionNumber": "3.2.8",
            "versionCode": "357",
            "x-brand": "Xiaomi",
            "x-machine-model": "23116PN5BC",
            "x-system-version": "SDK_INT=32;RELEASE=12",
            "Content-Type": "application/json;charset=utf-8",
        }
        req = {
            "url": BASE_URL + path + "?" + qs,
            "header": header,
            "method": "GET",
            "body": "",
        }
        return self._do(req).get("data") or {}

    def get_status_watch(self, vin: str) -> dict:
        """v3 watch 车况（备用）。"""
        req = self._build_request("GET", "/api/vus/v3/tab/vehicle/watch", query={"vin": vin, "terminal": "watch"})
        return self._do(req).get("data") or {}

    # ---------- OTA（2026-12-01 实测） ----------
    def get_ota_info(self, vin: str) -> dict:
        """只读查询待升级/升级中信息：android 签名 GET versionContent。

        2026-12-01 官方 App 抓包确认 v4 为当前端点；保留 v3 作为兼容兜底。
        v4 在升级中返回 otaStatus=5 + progressing{taskId,updProgress,elapsed*,remain*}；
        待升级返回 otaStatus=4 + newVersion{taskId,predictHours,predictMinutes}。
        纯只读，绝不触发下载/安装。
        """
        last_err: Exception | None = None
        for path in (PATH_OTA_VERSION_V4, PATH_OTA_VERSION):
            try:
                # 官方 App 抓包确认：versionContent 不带任何 query，vin 由 token 绑定
                req = self._build_request(
                    "GET", path,
                    app_key=PHONE_KEY, app_secret=PHONE_SECRET,
                )
                # 不参与签名，但服务端会看；与官方 App 抓包保持一致
                req["header"]["versionType"] = "ANDROID"
                req["header"]["deviceType"] = "android"
                data = self._do(req).get("data") or {}
                if isinstance(data, str):
                    data = json.loads(data)
                if isinstance(data, dict) and data:
                    return data
            except Exception as e:
                last_err = e
                _LOGGER.debug("智己: OTA 只读端点 %s 失败: %s", path, e)
        if last_err:
            raise last_err
        return {}

    def ota_operate(self, vin: str, task_id, target_version: str, book_time: int = 0) -> dict:
        """OTA 立即升级：POST /api/vus/v4/ota/operate。

        2026-12-01 官方 App 抓包实测的唯一写请求，签名已用抓包值 1:1 验证。
        注意：body 字段顺序参与签名，不能用 sort_keys_json() 重排。
        """
        body = {
            "bookTime": int(book_time or 0),
            "controlType": "IMMEDIATELY",
            "taskId": int(task_id),
            "vin": vin,
            "operateDevice": "ANDROID",
            "targetVehGlobalFwVer": str(target_version),
        }
        body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        req = self._build_request(
            "POST", PATH_OTA_OPERATE, body=body_str,
            app_key=PHONE_KEY, app_secret=PHONE_SECRET,
        )
        # 这些 header 不参与签名，但与官方 App 抓包保持一致，避免服务端附加校验
        req["header"].update({
            "versionType": "ANDROID",
            "deviceType": "android",
            "versionNumber": "3.2.8",
            "versionCode": "357",
            "x-brand": "Xiaomi",
            "x-machine-model": "23116PN5BC",
            "x-system-version": "SDK_INT=32;RELEASE=12",
            "deviceId": "2f8d302f7a1543d38804174a89986912a",
            "x-device-id": "bad7c0d0578d3d8c",
            "Content-Type": "application/json; charset=UTF-8",
        })
        r = self._do(req)
        code = str(r.get("resultCode") or r.get("code") or "")
        msg = str(r.get("message") or "")
        _LOGGER.warning(
            "智己: OTA 提交 %s taskId=%s target=%s → %s %s",
            PATH_OTA_OPERATE, task_id, target_version, code, msg,
        )
        return {
            "resultCode": code,
            "message": msg,
            "transactionId": r.get("transactionId"),
            "serverTime": r.get("serverTime"),
            "ok": code in (RC_OK, "0"),
            "raw": str(r)[:800],
        }

    def get_ota_release_notes(self, version_content_url: str) -> dict:
        """只读获取升级日志正文。从 versionContent 链接提取 shareId，POST queryByShareId。

        该端点在 cmc-preview.immotors.com，无需鉴权（页面自身公开调用）。
        返回 title/content(HTML)/createdTime/version[]/vehicleModel。纯只读。
        """
        if not version_content_url:
            return {}
        try:
            share_id = urllib.parse.parse_qs(
                urllib.parse.urlparse(version_content_url).query
            ).get("shareId", [None])[0]
        except Exception:
            share_id = None
        if not share_id:
            return {}
        url = OTA_RELEASE_BASE + OTA_RELEASE_PATH
        headers = {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": OTA_RELEASE_BASE,
            "Referer": version_content_url,
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 Mobile/15E148"
            ),
        }
        try:
            r = self.session.post(
                url, data=json.dumps({"shareId": share_id}, separators=(",", ":")).encode(),
                headers=headers, timeout=15,
            )
            d = r.json()
        except Exception as e:
            _LOGGER.debug("OTA 升级日志获取失败: %s", e)
            return {}
        if str(d.get("code") or d.get("resultCode") or "") not in ("10000", RC_OK, "0"):
            _LOGGER.debug("OTA 升级日志返回异常: %s", str(d)[:200])
            return {}
        return d.get("data") or {}

    def watch_fallback(self, vin: str) -> dict:
        """watch 端点 shadowData → {block: {key: val}, "_updateTime": ts}。

        用途：v6 全量车况有缓存滞后（实测停止充电后 hvBattery.bmsChargeStatus
        变 None 滞后 2 分钟以上），watch 通道实时准确。
        返回的区块/键名与 v6 category 同名，由调用方逐键补齐 None 字段。
        """
        d = self.get_status_watch(vin)
        shadow = ((d.get("vehicleData") or {}).get("shadowData")) or {}
        out: dict = {}
        if shadow.get("updateTime"):
            out["_updateTime"] = shadow["updateTime"]
        for blk in (
            "hvBattery", "period", "lock", "ac", "basic",
            "steeringWheel", "seat", "powerTrain",
        ):
            sub = shadow.get(blk)
            if isinstance(sub, dict) and sub:
                out[blk] = sub
        return out

    def get_home_info(self) -> dict:
        """App 首页账户信息：积分/签到状态（rightAccount 区块，账号级非车辆级）。

        rightAccount: points=积分, signDays=累计签到天数, needSign=今日是否待签,
        signUrl=签到 H5 页。2026-11-30 实测验证。
        """
        req = self._build_request("GET", "/api/csop-unify/home/info")
        d = self._do(req).get("data") or {}
        return d.get("rightAccount") or {}

    def daily_sign(self) -> dict:
        """每日签到。POST /api/csop-unify/user-sign/sign。

        返回 data.newSignDto: signSuccess/isToast/isBlind。
        服务端幂等（已签再按返回 success），可安全重复调用。2026-11-30 实测。
        """
        req = self._build_request("POST", "/api/csop-unify/user-sign/sign", body={})
        d = self._do(req).get("data") or {}
        dto = d.get("newSignDto") or {}
        if not dto.get("signSuccess"):
            raise IMCloudError("SIGN_FAIL", "签到未成功: " + json.dumps(dto, ensure_ascii=False))
        return dto

    # ---------- 里程统计（planet H5 通道，ios-h5 签名） ----------
    def get_mileage(self, vin: str, date: str | None = None) -> dict:
        """官方 App「里程/陪伴」页累计统计。date 默认今天。"""
        import datetime as _dt
        date = date or _dt.date.today().isoformat()
        path = "/app/planet/api/v1/drive/daily/imad"
        query = f"tripDate={date}&vin={vin}"
        ts = str(int(time.time() * 1000))
        nonce = "".join(_secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10))

        def _enc(s: str) -> str:
            return urllib.parse.quote(s, safe="")

        sign_src = (
            "GET%26" + _enc(path) + "%26"
            + _enc("x-app-key=ios-h5&x-encrypt=false&x-nonce=" + nonce + "&x-timestamp=" + ts)
        )
        sign_src += "%26" + _enc(query)
        sig = base64.b64encode(
            hmac.new(b"HeI3RTkQKBVQ59As", sign_src.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Authorization": "Bearer " + (self.token or ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://m.immotors.com",
            "Referer": "https://m.immotors.com/app/vehicle/control/drivingList",
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 ImmotorsApp/3.2.2"
            ),
            "vin": vin,
            "x-app-key": "ios-h5",
            "x-encrypt": "false",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": sig,
            "x-original-path": path,
        }
        r = self.session.get("https://m.immotors.com" + path + "?" + query, headers=headers, timeout=15)
        d = r.json()
        code = str(d.get("resultCode") or "")
        if code not in (RC_OK, "0"):
            raise IMCloudError(code, str(d.get("message")))
        return d.get("data") or {}

    # ---------- 行程 / 能耗 / 里程统计（planet H5 通道） ----------
    # 2026-11-30 实测打通：daily/new（日概览）、daily/trips（单日行程列表）、
    # energy/consumption（近 7 天电耗）、trip/date（某月有行程的日期）。
    # 响应是明文信封；个别接口可能包 cipherText，统一走解密兼容。
    H5_TRIP_AES_KEY = b"v1wDtdfcXXVqBzxy"

    def _planet_h5_get(self, path: str, query: str, vin: str, referer: str) -> dict:
        """ios-h5 签名的 planet GET；返回解密后的 data 字典。"""
        ts = str(int(time.time() * 1000))
        nonce = "".join(
            _secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10)
        )

        def _enc(s: str) -> str:
            return urllib.parse.quote(s, safe="")

        xs = "x-app-key=ios-h5&x-encrypt=false&x-nonce=" + nonce + "&x-timestamp=" + ts
        sign_src = "GET%26" + _enc(path) + "%26" + _enc(xs)
        if query:
            sign_src += "%26" + _enc(query)
        sig = base64.b64encode(
            hmac.new(b"HeI3RTkQKBVQ59As", sign_src.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Authorization": "Bearer " + (self.token or ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://m.immotors.com",
            "Referer": referer,
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 ImmotorsApp/3.2.2"
            ),
            "vin": vin,
            "x-app-key": "ios-h5",
            "x-encrypt": "false",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": sig,
            "x-original-path": path,
        }
        url = "https://m.immotors.com" + path + ("?" + query if query else "")
        # 这里不用共享 session：月里程聚合会并发请求，requests.Session 非线程安全
        r = requests.get(url, headers=headers, timeout=15)
        d = r.json()
        inner = d.get("data")
        if isinstance(inner, dict) and inner.get("cipherText"):
            try:
                from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

                raw = base64.b64decode(inner["cipherText"])
                dec = Cipher(
                    algorithms.AES(self.H5_TRIP_AES_KEY), modes.ECB()
                ).decryptor()
                out = dec.update(raw) + dec.finalize()
                pad = out[-1] if out else 0
                if 1 <= pad <= 16:
                    out = out[:-pad]
                plain = json.loads(out.decode("utf-8"))
                if isinstance(plain, dict) and "resultCode" in plain:
                    d = plain
                else:
                    d["data"] = plain
            except Exception as e:  # 解密失败按原响应处理，避免整条链路中断
                _LOGGER.debug("行程接口解密失败(%s): %s", path, e)
        code = str(d.get("resultCode") or d.get("code") or "")
        if code not in (RC_OK, "0"):
            raise IMCloudError(code, str(d.get("message") or ""))
        return d.get("data") or {}

    def get_daily_summary(self, vin: str, date: str) -> dict:
        """单日概览：dayMileage/dailyMileageDuration/averageVelocity/电耗/累计里程。"""
        return self._planet_h5_get(
            "/app/planet/api/v1/drive/daily/new",
            f"tripDate={date}&vin={vin}",
            vin,
            "https://m.immotors.com/app/vehicle/control/drivingList",
        )

    def get_daily_trips(self, vin: str, date: str, limit: int = 50) -> dict:
        """单日行程列表（offset 为页码，从 1 开始）。"""
        return self._planet_h5_get(
            "/app/planet/api/v1/drive/daily/trips",
            f"tripDate={date}&offset=1&limit={limit}",
            vin,
            "https://m.immotors.com/app/vehicle/control/drivingList",
        )

    def get_energy_consumption(self, vin: str, date: str) -> dict:
        """近 7 天电耗：averageValue + blocks[{dailyDate, avgPowerConsumptionPer100km}]。"""
        return self._planet_h5_get(
            "/app/planet/api/v1/drive/energy/consumption",
            f"queryDate={date}",
            vin,
            "https://m.immotors.com/app/vehicle/control/drivingList",
        )

    def get_trip_dates(self, vin: str, month: str) -> dict:
        """某月有行程的日期列表：hasTripDates=['YYYYMMDD', ...]。"""
        return self._planet_h5_get(
            "/app/planet/api/v1/drive/trip/date",
            f"tripMonth={month}&vin={vin}",
            vin,
            "https://m.immotors.com/app/vehicle/control/drivingList",
        )

    # 单段行程详情走 iOS 原生通道（vus v3），签名/解密密钥与 H5 通道不同
    IOS_SIGN_KEY = b"PYehVkDb5JjQHKG6"
    IOS_AES_KEY = b"IJJZzZieVt5f0K1g"

    def get_trip_detail(self, vin: str, trip_id: str, start_ms, end_ms) -> dict:
        """单段行程详情（含 GPS 轨迹 poiList）。

        签名复刻 ImMotorsApiClient.sendIosSignedRequestSync（2026-12-01 实测）：
        parts = [GET, urlencode(path), urlencode(nonce_part), urlencode(query)]
        用字面量 "%26" 连接后 HMAC-SHA256；响应 cipherText 用 iOS AES key 解。
        """
        path = "/api/vus/v3/drive/daily/trip/detail"
        q = {
            "tripId": str(trip_id),
            "tripStartTime": str(start_ms),
            "tripEndTime": str(end_ms),
        }
        query = "&".join(f"{k}={q[k]}" for k in sorted(q))
        ts = str(int(time.time() * 1000))
        nonce = ts + "@" + "".join(
            _secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
            for _ in range(15)
        )
        nonce_part = (
            "x-app-key=ios&x-encrypt=false&x-nonce=" + nonce + "&x-timestamp=" + ts
        )

        def _enc(s: str) -> str:
            return urllib.parse.quote(s, safe="")

        sign_str = "%26".join(
            [_enc("GET"), _enc(path), _enc(nonce_part), _enc(query)]
        )
        sig = base64.b64encode(
            hmac.new(self.IOS_SIGN_KEY, sign_str.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Authorization": "Bearer " + (self.token or ""),
            "Content-Type": "application/json;charset=UTF-8",
            "versionType": "IOS",
            "versionNumber": "3.2.2",
            "x-brand": "Apple",
            "x-machine-model": "iPhone 12",
            "User-Agent": (
                "IMMotors/3.2.2 (com.immotors.app; build:2608031656; iOS 17.0.0) "
                "Alamofire/5.9.1"
            ),
            "x-app-key": "ios",
            "x-encrypt": "false",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": sig,
            "vin": vin,
        }
        r = requests.get(BASE_URL + path + "?" + query, headers=headers, timeout=15)
        d = r.json()
        ct = d.get("cipherText")
        if ct:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            raw = base64.b64decode(ct)
            dec = Cipher(algorithms.AES(self.IOS_AES_KEY), modes.ECB()).decryptor()
            out = dec.update(raw) + dec.finalize()
            pad = out[-1] if out else 0
            if 1 <= pad <= 16:
                out = out[:-pad]
            d = json.loads(out.decode("utf-8"))
        code = str(d.get("resultCode") or d.get("code") or "")
        if code not in (RC_OK, "0"):
            raise IMCloudError(code, str(d.get("message") or ""))
        return d.get("data") or {}

    @staticmethod
    def _jnum(v) -> float:
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return 0.0

    def _fetch_day(self, vin: str, date: str) -> dict:
        """按天拉取并缓存精简概览（避免 attributes 塞入大量无关字段）。"""
        cached = self._day_cache.get(date)
        if cached is not None:
            return cached
        d = self.get_daily_summary(vin, date)
        item = {
            "date": date,
            "dayMileage": self._jnum(d.get("dayMileage")),
            "durationMin": self._jnum(d.get("dailyMileageDuration")),
            "avgSpeed": self._jnum(d.get("averageVelocity")),
            "avgPowerConsumptionPer100km": self._jnum(
                d.get("avgPowerConsumptionPer100km")
            ),
            "imadMileage": self._jnum(d.get("imadMileage")),
            "totalMileage": self._jnum(d.get("totalMileage")),
        }
        self._day_cache[date] = item
        return item

    def _fetch_day_safe(self, vin: str, date: str) -> None:
        try:
            self._fetch_day(vin, date)
        except Exception as e:
            _LOGGER.debug("日概览获取失败(%s): %s", date, e)

    def _fetch_trips(self, vin: str, date: str) -> list:
        cached = self._trip_cache.get(date)
        if cached is not None:
            return cached
        d = self.get_daily_trips(vin, date)
        trips = []
        tz_cn = _dt.timezone(_dt.timedelta(hours=8))

        def _ms(text: str) -> int:
            try:
                return int(
                    _dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=tz_cn)
                    .timestamp()
                    * 1000
                )
            except (TypeError, ValueError):
                return 0

        for b in d.get("blocks") or []:
            trips.append(
                {
                    "tripId": b.get("tripId"),
                    "tripStartTime": b.get("tripStartTime"),
                    "tripEndTime": b.get("tripEndTime"),
                    "startTimeMs": _ms(b.get("tripStartTime")),
                    "endTimeMs": _ms(b.get("tripEndTime")),
                    "tripDuration": self._jnum(b.get("tripDuration")),
                    "tripMileage": self._jnum(b.get("tripMileage")),
                    "imadMileage": self._jnum(b.get("imadMileage")),
                    "tripType": b.get("tripType"),
                    "sayHiCount": b.get("sayHiCount", 0),
                }
            )
        self._trip_cache[date] = trips
        return trips

    def _fetch_trips_safe(self, vin: str, date: str) -> None:
        try:
            self._fetch_trips(vin, date)
        except Exception as e:
            _LOGGER.debug("行程列表获取失败(%s): %s", date, e)

    def _refresh_monthly(self, vin: str, today: _dt.date, max_requests: int = 120) -> list:
        """最近 6 个月里程：按有行程日期逐日汇总，结果缓存 6 小时。"""
        now = time.time()
        if self._monthly_cache and now - self._monthly_ts < 21600:
            return list(self._monthly_cache.get("months") or [])
        months = []
        for i in range(5, -1, -1):
            total = today.month - i
            year = today.year
            while total <= 0:
                total += 12
                year -= 1
            months.append(f"{year:04d}-{total:02d}")
        used = 0
        for ym in months:
            try:
                d = self.get_trip_dates(vin, ym)
            except Exception as e:
                _LOGGER.debug("月份行程日期获取失败(%s): %s", ym, e)
                continue
            dates = []
            for raw in d.get("hasTripDates") or []:
                s = str(raw)
                if len(s) == 8 and s.isdigit():
                    dates.append(f"{s[:4]}-{s[4:6]}-{s[6:]}")
            # trip/date 实测会忽略 tripMonth，返回全部有行程日期；这里必须自行按月份过滤
            dates = sorted(x for x in set(dates) if x.startswith(ym))
            missing = [x for x in dates if x not in self._day_cache]
            if used + len(missing) > max_requests:
                missing = missing[: max(0, max_requests - used)]
            if missing:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(10, len(missing))) as ex:
                    list(ex.map(lambda day: self._fetch_day_safe(vin, day), missing))
                used += len(missing)
            km = round(
                sum(
                    self._day_cache[x]["dayMileage"]
                    for x in dates
                    if x in self._day_cache
                ),
                1,
            )
            self._monthly_cache.setdefault("by_month", {})[ym] = km
        result = [
            {"month": ym, "km": self._monthly_cache.get("by_month", {}).get(ym, 0)}
            for ym in months
        ]
        self._monthly_cache["months"] = result
        self._monthly_ts = now
        return result

    def get_journey_overview(self, vin: str, force: bool = False) -> dict:
        """官方 App「行程」页同源全览，供 HA 传感器/Web 页消费。

        5 分钟节流；月里程 6 小时缓存并分批补齐，不阻塞车况主链路。
        """
        now = time.time()
        if not force and self._journey_cache and now - self._journey_ts < 300:
            return self._journey_cache
        import datetime as _dt

        today = _dt.date.today()
        today_s = today.isoformat()
        summary = self.get_daily_summary(vin, today_s)
        imad = self.get_mileage(vin, today_s)
        energy = self.get_energy_consumption(vin, today_s)
        today_day = self._fetch_day(vin, today_s)
        self._fetch_trips(vin, today_s)

        dates7 = [
            (today - _dt.timedelta(days=i)).isoformat() for i in range(6, -1, -1)
        ]
        for day in dates7[:-1]:
            self._fetch_day_safe(vin, day)
            self._fetch_trips_safe(vin, day)
        monthly6 = self._refresh_monthly(vin, today)

        # 近 7 天 + 月内已缓存日期都给详情页，避免点开旧日期永远是空
        recent_limit = (today - _dt.timedelta(days=120)).isoformat()
        trips_by_date = {}
        for date, item in sorted(self._day_cache.items()):
            if date < recent_limit:
                continue
            trips = self._trip_cache.get(date) or []
            consume = item.get("avgPowerConsumptionPer100km") or 0
            kwh = round(item.get("dayMileage", 0) * consume / 100, 1)
            trips_by_date[date] = {
                "label": date[5:].replace("-", "/"),
                "dayMileage": item.get("dayMileage", 0),
                "durationMin": item.get("durationMin", 0),
                "avgSpeed": item.get("avgSpeed", 0),
                "imadMileage": item.get("imadMileage", 0),
                "totalKwh": kwh,
                "trips": [
                    {
                        **t,
                        "time": (t.get("tripStartTime") or "")[11:16],
                        "km": t.get("tripMileage", 0),
                        "imadKm": t.get("imadMileage", 0),
                        "dur": f"{int(t.get('tripDuration') or 0)}m",
                        "avgConsume": consume,
                        "kwh": round((t.get("tripMileage") or 0) * consume / 100, 2),
                    }
                    for t in trips
                ],
            }

        today_kwh = round(
            today_day.get("dayMileage", 0)
            * today_day.get("avgPowerConsumptionPer100km", 0)
            / 100,
            1,
        )
        result = {
            "vin": vin,
            "date": today_s,
            "totalMileage": self._jnum(
                summary.get("totalMileage") or imad.get("totalMileage")
            ),
            "imadTotalMileage": self._jnum(
                imad.get("imadTotalMileage") or summary.get("imadTotalMileage")
            ),
            "activeDays": int(summary.get("activeDays") or 0),
            "hasTripDates": [
                str(x)
                for x in (summary.get("hasTripDates") or imad.get("hasTripDates") or [])
            ],
            "today": {
                "dayMileage": today_day.get("dayMileage", 0),
                "durationMin": today_day.get("durationMin", 0),
                "avgSpeed": today_day.get("avgSpeed", 0),
                "imadMileage": today_day.get("imadMileage", 0),
                "totalKwh": today_kwh,
                "trips": trips_by_date.get(today_s, {}).get("trips", []),
            },
            "recentEnergyDays": [
                {
                    "date": b.get("dailyDate"),
                    "val": self._jnum(b.get("avgPowerConsumptionPer100km")),
                }
                for b in (energy.get("blocks") or [])
            ],
            "energyAverage": self._jnum(energy.get("averageValue")),
            "recent7NaturalDays": [self._day_cache[d] for d in dates7 if d in self._day_cache],
            "monthly6": monthly6,
            "tripsByDate": trips_by_date,
            "updatedAt": _dt.datetime.now().isoformat(timespec="seconds"),
        }
        self._journey_cache = result
        self._journey_ts = now
        return result

    # ---------- 原石（planet csop 通道，ios-h5 签名 + AES 解密） ----------
    H5_STONE_AES_KEY = b"v1wDtdfcXXVqBzxy"  # 三方 APK ImMotorsApiClient.decryptAesEcb 同源

    def _ios_h5_post(self, path: str, body_obj: dict, timeout: float = 15) -> dict:
        """planet H5 POST：签名含 body（紧凑 JSON），x-original-path 必须为完整 URL。"""
        body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False)
        url = "https://m.immotors.com" + path
        ts = str(int(time.time() * 1000))
        nonce = "".join(_secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10)).lower()
        xs = "x-app-key=ios-h5&x-encrypt=false&x-nonce=" + nonce + "&x-timestamp=" + ts

        def _enc(s: str) -> str:
            return urllib.parse.quote(s, safe="")

        sign_src = "POST%26" + _enc(url) + "%26" + _enc(xs) + "%26" + _enc(body)
        sig = base64.b64encode(
            hmac.new(b"HeI3RTkQKBVQ59As", sign_src.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Authorization": "Bearer " + (self.token or ""),
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            "Origin": "https://m.immotors.com",
            "Referer": "https://m.immotors.com/app/csop/stone",
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 ImmotorsApp/3.2.2"
            ),
            "x-app-key": "ios-h5",
            "x-encrypt": "false",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": sig,
            "x-original-path": url,
        }
        r = self.session.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
        return r.json()

    def _h5_decrypt(self, resp: dict, aes_key: bytes | None = None) -> dict:
        """H5 响应解密：AES/ECB/PKCS5。

        信封有两种：① data.cipherText（原石/行程）；② root 层裸 cipherText（登录接口）。
        解密出的明文若自带 resultCode 则整体替换；否则塞回 data。
        """
        data = resp.get("data") if isinstance(resp, dict) else None
        ct = (data or {}).get("cipherText") if isinstance(data, dict) else None
        at_root = False
        if not ct and isinstance(resp, dict):
            ct = resp.get("cipherText")
            at_root = bool(ct)
        if not ct:
            return resp
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = aes_key or self.H5_STONE_AES_KEY
        raw = base64.b64decode(ct)
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        out = dec.update(raw) + dec.finalize()
        pad = out[-1] if out else 0
        if 1 <= pad <= 16:
            out = out[:-pad]
        inner = json.loads(out.decode("utf-8"))
        if at_root and isinstance(inner, dict):
            # 裸信封：明文即整个响应，把外层字符串字段（如解析失败时的补充字段）合并进来
            for k, v in resp.items():
                if isinstance(v, str) and k not in inner:
                    inner[k] = v
            return inner
        if isinstance(inner, dict) and "resultCode" in inner:
            return inner
        resp["data"] = inner
        return resp

    def get_stone_info(self) -> dict:
        """原石余额（官方 App「原石」页同源）。

        两步链路（2026-11-30 实测 11.72451301 与三方 App/官方页一致）：
        1. POST csop/v3/account/list（body {}）→ 解密 → 取 type=PERSON 的 accountId
        2. POST csop/v3/lambahead/list（legalFlag 必须为布尔 false，传 0 会回「系统维护中」）
           → 解密 → data.lambaheadCount/lambaheadTotal + 明细 list
        """
        r1 = self._h5_decrypt(self._ios_h5_post("/app/planet/api/v1/csop/v3/account/list", {}))
        if str(r1.get("resultCode")) not in ("200", "success"):
            raise IMCloudError(str(r1.get("resultCode")), "原石账户查询失败: " + str(r1.get("message")))
        account_id = ""
        for item in (r1.get("data") or {}).get("list") or []:
            aid = (item.get("accountId") or "").strip()
            if aid:
                account_id = aid
                if (item.get("type") or "").strip().upper() == "PERSON":
                    break
        if not account_id:
            raise IMCloudError("NO_ACCOUNT", "未找到 PERSON 账户")
        body = {
            "pageNum": 1, "pageSize": 10, "transferType": "", "accountId": account_id,
            "types": [], "vins": [], "legalFlag": False, "startDate": "", "endDate": "",
        }
        r2 = self._h5_decrypt(self._ios_h5_post("/app/planet/api/v1/csop/v3/lambahead/list", body))
        if str(r2.get("resultCode")) not in ("200", "success"):
            raise IMCloudError(str(r2.get("resultCode")), "原石余额查询失败: " + str(r2.get("message")))
        d2 = r2.get("data") or {}
        txs = d2.get("list") or []
        out = {
            "count": d2.get("lambaheadCount"),
            "total": d2.get("lambaheadTotal"),
            "txTotal": d2.get("total"),
            "accountId": account_id,
        }
        if txs:
            last = txs[0]
            out.update({
                "lastTxType": last.get("txType"),
                "lastTxTime": last.get("txTime"),
                "lastTxValue": last.get("value"),
            })
        return out

    def get_account_info(self) -> dict:
        """用当前账号 token 反查账号信息（uid / superId / 昵称）。

        三种 token（扫码 / 手机号 / 手动粘贴）等价，均可调用本方法。
        走 ios-h5 通道、Bearer 当前 token：
          GET /api/login/v3/user/info/current → data 里含：
            uid        = <userAccountId>（控车 userAccountId，entry.account_id 存的就是它）
            superId    = <superId>（账号唯一 ID，跨 token 稳定，适合做账号一致性判据）
            nickname   = 昵称；phoneNumber = 手机号（便于用户辨认账号）
        注意：另一条 csop account/list 返回的 accountId 其实=superId（原石账户），
        不是控车 uid，不能拿来当 entry.account_id，故仅作 superId 的兜底。

        返回 {'accountId'(uid), 'superId', 'nickname', 'phoneNumber'}；
        任一路失败不致命，取到哪个算哪个。
        """
        from .const import PATH_H5_USER_INFO

        out: dict[str, str] = {
            "accountId": "", "superId": "", "nickname": "", "phoneNumber": "",
        }

        def _find(obj, key, depth=0):
            if not isinstance(obj, dict) or depth > 8:
                return None
            if key in obj:
                return obj[key]
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    r = _find(v, key, depth + 1) if isinstance(v, dict) else None
                    if r is not None:
                        return r
            return None

        # 1) user/info/current → uid(控车accountId) + superId + 昵称/手机号
        try:
            u = self._login_h5_request(
                "GET", PATH_H5_USER_INFO, query="clientType=WXAPP", token=self.token
            )
            if str(u.get("resultCode")) in ("200", "0", ""):
                data = u.get("data") or {}
                uid = data.get("uid") or _find(u, "uid")
                sid = data.get("superId") or _find(u, "superId")
                nick = data.get("nickname") or ""
                phone = data.get("phoneNumber") or ""
                if uid:
                    out["accountId"] = str(uid)     # 与 entry.account_id 同源，控车用
                if sid:
                    out["superId"] = str(sid)        # 账号一致性判据用
                if nick:
                    out["nickname"] = str(nick)
                if phone:
                    out["phoneNumber"] = str(phone)
        except Exception as e:
            _LOGGER.debug("user/info 反查账号信息失败: %s", e)

        # 2) csop account/list → 兜底补 superId（该链路 accountId 实为 superId，非控车 uid）
        if not out["superId"]:
            try:
                r1 = self._h5_decrypt(
                    self._ios_h5_post("/app/planet/api/v1/csop/v3/account/list", {})
                )
                for item in (r1.get("data") or {}).get("list") or []:
                    aid = (item.get("accountId") or "").strip()
                    if not aid:
                        continue
                    out["superId"] = aid
                    if (item.get("type") or "").strip().upper() == "PERSON":
                        break
            except Exception as e:
                _LOGGER.debug("account/list 反查 superId 失败: %s", e)
        return out

    # ---------- 手机号+短信验证码登录（ios-h5 通道；逆向自无感钥匙 h5.c） ----------
    def _login_h5_request(
        self,
        method: str,
        path: str,
        body_obj: dict | None = None,
        query: str = "",
        token: str | None = None,
        referer: str = "https://m.immotors.com/",
        timeout: float = 15,
    ) -> dict:
        """ios-h5 签名请求，返回解密后的 JSON。

        与 _ios_h5_post 同源但更通用：GET/POST、可选 token、x-original-path 规则同 h5.c
        （GET=path，POST=完整 URL；query 参与 GET 签名）。登录三个接口都走这里。
        """
        from .const import H5_BASE, H5_SIGN_KEY

        method = method.upper()
        body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False) if body_obj is not None else ""
        url = H5_BASE + path + (("?" + query) if query else "")
        ts = str(int(time.time() * 1000))
        nonce = "".join(
            _secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10)
        ).lower()

        def _enc(s: str) -> str:
            return urllib.parse.quote(s, safe="")

        xs = "x-app-key=ios-h5&x-encrypt=false&x-nonce=" + nonce + "&x-timestamp=" + ts
        if method == "GET":
            sign_src = "GET%26" + _enc(path) + "%26" + _enc(xs)
            if query:
                sign_src += "%26" + _enc(query)
        else:
            sign_src = "POST%26" + _enc(url) + "%26" + _enc(xs) + "%26" + _enc(body)
        sig = base64.b64encode(
            hmac.new(H5_SIGN_KEY, sign_src.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            "Origin": "https://m.immotors.com",
            "Referer": referer,
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 ImmotorsApp/3.2.2"
            ),
            "x-app-key": "ios-h5",
            "x-encrypt": "false",
            "x-nonce": nonce,
            "x-timestamp": ts,
            "x-signature": sig,
            "x-original-path": path if method == "GET" else url,
        }
        tk = token if token is not None else self.token
        if tk:
            headers["Authorization"] = "Bearer " + tk
        if method == "GET":
            r = self.session.get(url, headers=headers, timeout=timeout)
        else:
            r = self.session.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
        try:
            raw_resp = r.json()
        except Exception as e:
            raise IMCloudError("HTTP", f"非JSON响应[{r.status_code}]: {r.text[:120]}") from e
        from .const import H5_AES_KEY

        return self._h5_decrypt(raw_resp, aes_key=H5_AES_KEY)

    def h5_get_captcha(self) -> dict:
        """取图形验证码（云端要求人机验证时）。

        返回 {'state': str, 'png_b64': str}；png_b64 是原始 PNG 的 base64。
        """
        from .const import PATH_H5_CAPTCHA

        resp = self._login_h5_request("GET", PATH_H5_CAPTCHA, token="")
        code = str(resp.get("resultCode") or "")
        data = resp.get("data") or {}
        def _find(obj, key, depth=0):
            if not isinstance(obj, dict) or depth > 6:
                return None
            if key in obj:
                return obj[key]
            for v in obj.values():
                if isinstance(v, dict):
                    r = _find(v, key, depth + 1)
                    if r is not None:
                        return r
            return None
        state = _find(data, "state") or _find(resp, "state") or ""
        png = _find(data, "png-data") or _find(data, "pngData") or _find(resp, "png-data") or ""
        if code not in ("200", "0", ""):
            raise IMCloudError(code, str(resp.get("message") or "取图形验证码失败"))
        if not state or not png:
            raise IMCloudError("CAPTCHA_FIELDS", "图形验证码响应缺 state/png-data")
        return {"state": str(state), "png_b64": str(png)}

    def h5_sms_send(self, phone: str, state: str = "", captcha: str = "") -> dict:
        """发送短信验证码。

        state/captcha 为图形验证码的 state 与用户输入值（无需人机验证时传空）。
        返回 {'smsStateCode': str}（登录时要回传）。
        """
        from .const import PATH_H5_SMS_SEND

        body = {
            "phoneNumber": phone,
            "state": state or "",
            "captcha": captcha or "",
            "smsType": "1",
        }
        resp = self._login_h5_request("POST", PATH_H5_SMS_SEND, body_obj=body, token="")
        code = str(resp.get("resultCode") or "")
        msg = str(resp.get("message") or "")
        sms_state = resp.get("smsStateCode")
        def _find(obj, key, depth=0):
            if not isinstance(obj, dict) or depth > 6:
                return None
            if key in obj:
                return obj[key]
            for v in obj.values():
                if isinstance(v, dict):
                    r = _find(v, key, depth + 1)
                    if r is not None:
                        return r
            return None
        if sms_state is None:
            sms_state = _find(resp, "smsStateCode") or ""
        if code not in ("200", "0", ""):
            raise IMCloudError(code, msg or "发送短信失败")
        return {"smsStateCode": str(sms_state)}

    def h5_sms_login(self, phone: str, sms_code: str, sms_state: str) -> dict:
        """短信码登录，返回 {'token', 'superId', 'accountId'}。

        deviceID = md5("XiaomiRedmi K20 Pro" + phone)（h5.c 原样）。
        失败抛 IMCloudError；token 缺失时按云端 message 报错。
        """
        import hashlib as _hashlib
        from .const import PATH_H5_SMS_LOGIN, PATH_H5_USER_INFO

        dev_src = ("XiaomiRedmi K20 Pro" + phone).encode("utf-8")
        dev_id = _hashlib.md5(dev_src).hexdigest()
        body = {
            "aliDeviceId": None,
            "clientType": "APP",
            "deviceID": dev_id,
            "deviceType": "android",
            "openid": None,
            "phoneManufacturer": "Xiaomi",
            "phoneNumber": phone,
            "smsCode": sms_code,
            "smsStateCode": sms_state or "",
            "wxAccessToken": None,
            "wxUnionid": None,
            "yidunRiskCheck": None,
        }
        resp = self._login_h5_request("POST", PATH_H5_SMS_LOGIN, body_obj=body, token="")
        code = str(resp.get("resultCode") or "")
        msg = str(resp.get("message") or "")

        def _find(obj, key, depth=0):
            if not isinstance(obj, dict) or depth > 8:
                return None
            if key in obj:
                return obj[key]
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    r = _find(v, key, depth + 1) if isinstance(v, dict) else None
                    if r is not None:
                        return r
            return None

        def _find_jwt(obj, depth=0):
            if isinstance(obj, str):
                return obj if obj.startswith("eyJ") else None
            if isinstance(obj, dict):
                for v in obj.values():
                    r = _find_jwt(v, depth + 1)
                    if r:
                        return r
            elif isinstance(obj, list):
                for v in obj:
                    r = _find_jwt(v, depth + 1)
                    if r:
                        return r
            return None

        token = ""
        for k in ("accessToken", "access_token", "token", "authorization"):
            v = _find(resp, k)
            if isinstance(v, str) and v:
                token = v
                break
        if not token:
            token = _find_jwt(resp) or ""
        super_id = str(_find(resp, "superId") or "")
        account_id = str(_find(resp, "accountId") or "")

        if not token:
            raise IMCloudError(code or "LOGIN_FAIL", msg or "登录失败，未取得 token")
        # 兜底：user/info 补 superId
        if not super_id:
            try:
                u = self._login_h5_request(
                    "GET", PATH_H5_USER_INFO, query="clientType=WXAPP", token=token
                )
                s2 = _find(u, "superId")
                if s2:
                    super_id = str(s2)
            except Exception as e:
                _LOGGER.debug("user/info 补 superId 失败: %s", e)
        return {"token": token, "superId": super_id, "accountId": account_id}

    def get_vehicle_list(self) -> list[dict]:
        """账号车库（GET /api/vus/v3/tab/list）。

        返回 [{'vin','name','plate','model','brand','color','role','raw'}, ...]。
        用现有 self.token（手表或 H5 token 均可，实测两者都能调通）。
        """
        from .const import PATH_VEHICLE_LIST

        resp = self._build_request("GET", PATH_VEHICLE_LIST)
        data = self._do(resp).get("data") or {}
        blocks = data.get("blocks") or []
        out = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            vin = str(b.get("tabNo") or b.get("vin") or "").strip().upper()
            if not vin:
                continue
            out.append({
                "vin": vin,
                "name": b.get("vehicleName") or "",
                "plate": b.get("licensePlate") or "",
                "model": b.get("modelCode") or "",
                "brand": b.get("brandCode") or "",
                "color": b.get("externalColorCode") or "",
                "role": b.get("role") or "",
                "raw": b,
            })
        return out

    # ---------- 控车 ----------
    def wakeup(self, vin: str) -> dict:
        req = self._build_request("POST", "/api/vus/v3/udp/wakeup", body={"vin": vin})
        return self._do(req, timeout=10)

    def control(
        self,
        vin: str,
        command_type: str,
        value: str,
        use_control3: bool = True,
        wake_first: bool = True,
        operate_device: str = "watch",
        account_id: str | None = None,
    ) -> dict:
        """发送控车指令。返回 {"result": resp, "pending": bool}。
        pending=True 表示 22185（TBox 深睡排队，状态轮询验证）。"""
        if wake_first:
            try:
                self.wakeup(vin)
            except IMCloudError as e:
                _LOGGER.debug("wakeup 忽略错误: %s", e)
        payload = {
            "commandType": command_type,
            "commandValue": value,
            "duration": 0,
            "operateDevice": operate_device,
            "userAccountId": account_id or self.account_id or "",
            "vin": vin,
        }
        path = "/api/vus/v4/vehicle/control3" if use_control3 else "/api/vus/v3/vehicle/control"
        req = self._build_request("POST", path, body=payload)
        try:
            resp = self._do(req)
            # 实测 control3 返回 data.eventId（v3 通道为 vcsEventId），两个都取
            rd = resp.get("data") or {}
            event_id = rd.get("vcsEventId") or rd.get("eventId") or ""
            return {"result": resp, "pending": False, "eventId": event_id}
        except IMCloudError as e:
            if e.is_pending:
                return {"result": {"resultCode": e.code, "message": e.message}, "pending": True, "eventId": ""}
            raise

    def control_chain(self, vin: str, chain: list[tuple[bool, str, str]]) -> dict:
        """指令链：control3 主通道 + v3 兜底。"""
        last = None
        for use3, ctype, value in chain:
            try:
                last = self.control(vin, ctype, value, use_control3=use3)
            except IMCloudError as e:
                if e.is_auth:
                    raise
                last = {"result": {"resultCode": e.code, "message": e.message}, "pending": False, "eventId": ""}
            r = last.get("result") or {}
            if str(r.get("resultCode")) in (RC_OK, "0"):
                return last
        return last or {}

    def control_result(self, event_id: str) -> dict:
        req = self._build_request(
            "GET", "/api/vus/v3/vehicle/control/result/watch", query={"vcsEventId": event_id}
        )
        return self._do(req).get("data") or {}

    def sentry(self, vin: str, on: bool) -> dict:
        body = {
            "sentryModeReq": 1 if on else 2,
            "sentryModeSource": 2,
            "rearViewMirrorTypeReq": 0,
            "vin": vin,
        }
        req = self._build_request("POST", "/api/vus/v4/vehicle/sentry/model", body=body)
        try:
            resp = self._do(req)
            return {"result": resp, "pending": False}
        except IMCloudError as e:
            if e.is_pending:
                return {"result": {"resultCode": e.code}, "pending": True}
            raise
