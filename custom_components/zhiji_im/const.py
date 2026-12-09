"""智己汽车 HA 集成 - 常量与指令表."""
from __future__ import annotations

DOMAIN = "zhiji_im"

BASE_URL = "https://mh.immotors.com"

# smartwatch 通道签名常量（逆向自 com.immotors.wear.vela RPK）
APP_KEY = "smartwatch"
APP_SECRET = "hOnV8h4st63qnrNl"
DEVICE_TYPE = "watch"
VERSION_NUMBER = "1.0.4"
VERSION_CODE = 104
BRAND = "Xiaomi"
MODEL = "Watch S4"

# android 通道（官方 App 同款签名，用于手表白名单不含的指令，如冰箱）
PHONE_KEY = "android"
PHONE_SECRET = "RPbDm707cdAp414j"

# 接口路径
PATH_STATUS_V6 = "/api/vus/v6/tab/vehicle"
PATH_STATUS_V3 = "/api/vus/v3/tab/vehicle/watch"
PATH_CONTROL3 = "/api/vus/v4/vehicle/control3"
PATH_CONTROL_V3 = "/api/vus/v3/vehicle/control"
PATH_WAKEUP = "/api/vus/v3/udp/wakeup"
PATH_CONTROL_RESULT = "/api/vus/v3/vehicle/control/result/watch"
PATH_SENTRY = "/api/vus/v4/vehicle/sentry/model"
PATH_BIND_AUTH_CODE = "/api/login/v3/smartwatch/bind-auth-code"
PATH_BIND_RESULT = "/api/login/v3/smartwatch/bind-result"
PATH_BIND = "/app/login/v3/smartwatch/bind"            # App 侧确认绑定（逆向自官方主 App BindWatchRequest）
PATH_UNBIND = "/app/login/v3/smartwatch/unbind"        # 解绑 deviceId（reauth 清理临时 ID 用）
PATH_AUTH = "/api/login/v3/smartwatch/authentication"
BIND_ENV = "prod"  # BindWatchRequest.env 实测取值，绑定成功返回 {"env":"prod"}
# bind 请求体里登记的设备品牌/型号（云端只原样存储，不做白名单校验）。
# 早期版本误拼成 HomeAssisrant（少一个 t），已纠正为 HomeAssistant；
# 旧绑定在 App 列表里可能仍显示 HomeAssisrant，属同一设备。
# 注意：签名 header 的 x-brand/x-machine-model 仍是 BRAND/MODEL(Xiaomi/Watch S4)，两者互不影响。
BIND_BRAND = "HomeAssistant"
BIND_MODEL = "HomeAssistant"
# reauth 扫码用的临时 deviceId 专用品牌/型号：与正式设备区分，
# 万一云端残留可从 watchList 一眼识别并精准解绑（用户 2026-12-07 指定）。
TMP_BIND_BRAND = "HA-TmpBind"
TMP_BIND_MODEL = "HA-TmpBind"

# ---- 手机号+短信验证码登录（m.immotors.com / ios-h5 通道，逆向自无感钥匙 h5.c） ----
H5_BASE = "https://m.immotors.com"
H5_SIGN_KEY = b"HeI3RTkQKBVQ59As"
H5_AES_KEY = b"v1wDtdfcXXVqBzxy"
PATH_H5_CAPTCHA = "/api/login/v3/user/captcha"           # GET 图形验证码（触发 20009 时用）
PATH_H5_SMS_SEND = "/app/login/v4/user/mobileSMSSend"    # POST 发短信
PATH_H5_SMS_LOGIN = "/app/login/v4/user/mobileSMSLogin"  # POST 短信码登录 → token+superId
PATH_H5_USER_INFO = "/api/login/v3/user/info/current"    # GET 兜底取 superId
PATH_VEHICLE_LIST = "/api/vus/v3/tab/list"               # GET 账号车库（blocks[].tabNo=VIN）

# 手表绑定二维码链接模板（brand/model 可参数化：reauth 临时 ID 用 HA-TmpBind 便于云端识别残留）
BIND_QR_TEMPLATE = (
    "immotors://watch/login?deviceId={device_id}&deviceType=watch"
    "&brand={brand}&model={model}&verifyCode={code}"
)

# ---- 指令值格式（2026-11-30 实测通过） ----
# RMT_AC: "2:30:{temp}"=开空调并设温, "6:30:{temp}"=仅设温, "0"=关,
#         "3:30"=极速制冷开, "8"=极速制冷关, "4:30"=极速加热开, "9"=极速加热关
AC_ON = "2:30:{temp}"
AC_SET_TEMP = "6:30:{temp}"
AC_OFF = "0"
AC_FAST_COOL_ON = "3:30"
AC_FAST_COOL_OFF = "8"
AC_FAST_WARM_ON = "4:30"
AC_FAST_WARM_OFF = "9"

# RMT_SEAT: "{功能}:{档位}:{座位}"  功能 1=加热 2=通风 3=方向盘
SEAT_HEAT = "1:{level}:{seat}"
SEAT_VENT = "2:{level}:{seat}"
WHEEL_HEAT_ON = "3:3:9"
WHEEL_HEAT_OFF = "3:0:9"

# 三方 App 实测指令（control3 + ANDROID）：value = "{档位0-3}:{座位位码}"
# 位码：主驾=1 副驾=2 二排左=4 二排右=8（三方 App 仅含这 4 个，
# 三排按位掩码推测 16/32，未经实测，若不支持则删掉这两个滑块）
SEAT_HEATING_CMD = "SEAT_HEATING"
SEAT_VENT_CMD = "SEAT_VENT"
SEAT_BITMASK = {
    "driver": 1,
    "passenger": 2,
    "rear_left": 4,
    "rear_right": 8,
    "third_left": 16,    # 未验证
    "third_right": 32,   # 未验证
}
# 车况回读字段（v6 category.seat）：fl/fr=前排, sl/sr=二排, tl/tr=三排
SEAT_STATE_FIELD = {
    ("driver", "heat"): "flSeatHeatLvl",
    ("driver", "vent"): "flSeatVentLvl",
    ("passenger", "heat"): "frSeatHeatLvl",
    ("passenger", "vent"): "frSeatVentLvl",
    ("rear_left", "heat"): "slSeatHeatLvl",
    ("rear_left", "vent"): "slSeatVentLvl",
    ("rear_right", "heat"): "srSeatHeatLvl",
    ("rear_right", "vent"): "srSeatVentLvl",
    ("third_left", "heat"): "tlSeatHeatLvl",
    ("third_right", "heat"): "trSeatHeatLvl",
}

# ---- 座椅按摩（MQTT seat 域，2026-12-07 四座真车验证）----
# 依赖：必须先开按摩（seatMassageSwitch）才能 set/get 模式与力度；关着时 get 返回 ret=1
# 关闭推荐用 "0"（运行中发 off 偶发被忽略）
MASSAGE_POS = {"driver": "0", "passenger": "1", "rear_left": "2", "rear_right": "3"}
MASSAGE_SEATS = [
    ("driver", "主驾"),
    ("passenger", "副驾"),
    ("rear_left", "二排左"),
    ("rear_right", "二排右"),
]
# 模式中文名（部位决定可用模式子集）
MASSAGE_MODES = {
    "mode1": "美臀激活",
    "mode2": "轻柔猫步",
    "mode3": "波浪放松",
    "mode4": "动态舒压",
    "mode5": "全身舒展",
    "mode6": "推拿唤醒",
    "mode7": "敲揉舒压",
    "mode8": "揉搓活血",
    "mode9": "腰部古法",
}
# 部位表兜底（车机在线时以 getAIOSSeatMassageBodyList 拉到的为准）
# 四座差异：副驾/二排左是简化按摩（部位不同名且无模式）；二排右臀部少 mode4
MASSAGE_BODIES_DEFAULT = {
    "driver": [
        {"value": "shoulderandwaistandlowerbody", "name": "全身", "modes": []},
        {"value": "shoulderandwaist", "name": "背部", "modes": ["mode5", "mode6", "mode7", "mode8", "mode9"]},
        {"value": "cushion", "name": "臀部", "modes": ["mode1", "mode2", "mode3", "mode4"]},
    ],
    "passenger": [
        {"value": "shoulderandwaist", "name": "全背", "modes": []},
        {"value": "shoulder", "name": "上腰部", "modes": []},
        {"value": "waist", "name": "下腰部", "modes": []},
    ],
    "rear_left": [
        {"value": "shoulderandwaist", "name": "全背", "modes": []},
        {"value": "shoulder", "name": "上腰部", "modes": []},
        {"value": "waist", "name": "下腰部", "modes": []},
    ],
    "rear_right": [
        {"value": "shoulderandwaistandlowerbody", "name": "全身", "modes": []},
        {"value": "shoulderandwaist", "name": "背部", "modes": ["mode5", "mode6", "mode7", "mode8", "mode9"]},
        {"value": "cushion", "name": "臀部", "modes": ["mode1", "mode2", "mode3"]},
    ],
}
MASSAGE_STRENGTHS_DEFAULT = [
    {"value": "low", "name": "低"},
    {"value": "mid", "name": "中"},
    {"value": "high", "name": "高"},
]

# 充电口盖远程开关（待实测验证后做成实体；value 格式未确认，三方 App 仅见 commandType）
# CONTROL_OPEN_NORMAL_CHARGING_PORT / CONTROL_CLOSE_NORMAL_CHARGING_PORT
# 官方模型配对：requestChargeCapOpenClose

# V2L 远程放电（2026-11-30 探测结论：云端无此指令，不可远程开启放电）
# 证据链：① 31 个候选指令名（RMT_V2L*/RMT_DISCHARGE*/RMT_POWER_SUPPLY/RMT_BOOKING_DISCHARGE/
#   RMT_VTOL 等，v4 control3 与 v3 control 双通道）全部返回 22185，与假指令 RMT_NOT_EXIST_XXXX
#   行为一致；对照真指令 RMT_FRIDGE/RMT_BATTERY_WARM 同时刻均 200 → 22185=指令不存在
# ② 仿 sentry 专用端点 /api/vus/v4/vehicle/{v2l,discharge}/* 全部 404
# ③ 官方 APK 主 dex 无 discharge/v2l/ofbd/「放电」任何字符串（App 原生层无远程放电入口）
# ④ 公开资料（2024-2026）均只有车机屏「对外供电→立即放电」操作；车主帖明确反馈 App 无法放电
# 推测为高压安全设计：放电中拔枪会锁死充电口，须在车机旁操作确认
# 车况侧：bmsOfbdChrgrOtptVol/Crnt 已确认是直流充电桩输出，不是 V2L 放电；
# 不能用于判断 V2L。V2L 状态字段待确认。
V2L_REMOTE_UNAVAILABLE = True

# RMT_WINDOW: "1:254"=通风, "2:254"=全关, "3:254"=全开（2026-11-30 实测 0→100%）
WINDOW_VENT = "1:254"
WINDOW_CLOSE = "2:254"
WINDOW_OPEN = "3:254"
# 关窗行程时间（秒）：全关指令发出后车窗 100%→0% 有行程，期间车况仍报"开"，
# 开关在此窗口内乐观显示"关"；开窗无延迟（位置立即 >0%，状态自然跟随）
WINDOW_CLOSE_TRAVEL_SECONDS = 20

# 后备箱尾门（2026-12-07 云端穷尽实测：control3 + RMT_TAILGATE，ANDROID 设备）
# 开 = "1:*"（全开，Y 非开度百分比；实测 1:100/1:50 都是全开）；关 = "2:0"
# 注意：车端防夹/人员检测会在人在车旁时拒绝关指令，属安全策略非 bug。
TAILGATE_OPEN = "1:254"
TAILGATE_CLOSE = "2:0"
TAILGATE_CMD = "RMT_TAILGATE"
TAILGATE_TRAVEL_SECONDS = 12  # 开/关行程时间，期间车况滞后，乐观显示目标态

# 锁车（control3 优先，v3 兜底）
LOCK_3 = ("RMT_LOCK_UNLOCK", "1")
LOCK_V3 = ("DOOR_LOCK_UNLOCK", "1")
UNLOCK_3 = ("RMT_LOCK_UNLOCK", "2")
UNLOCK_V3 = ("DOOR_LOCK_UNLOCK", "2")

# 灯光喇叭
FLASH_LIGHT = ("RMT_LIGHT_AND_WHISTLE", "1")
FLASH_V3 = ("LIGHT_AND_WHISTLE", "3")

# 冰箱（需车辆下电；commandValue = 开关:温度:时长h）
FRIDGE_ON = ("RMT_FRIDGE", "1:{temp}:{duration}")
FRIDGE_OFF = ("RMT_FRIDGE", "2:8:12.0")
FRIDGE_CMD = "RMT_FRIDGE"
FRIDGE_TEMP_MIN = -20          # 制冷温区（负温支持，配置未下发，车端校验）
FRIDGE_TEMP_MAX = 15
FRIDGE_HEAT_MIN = 35           # 加热温区（displayConfig.fridge）
FRIDGE_HEAT_MAX = 50
FRIDGE_DURATION_MIN = 1.0      # 连续工作时长(小时)
FRIDGE_DURATION_MAX = 48.0
FRIDGE_DURATION_DEFAULT = 12.0

# ---- 充电（2026-11-30 实测通过） ----
# 立即充电/停止: control3 + RMT_CHARGE_START_STOP, value "1"=开始 "2"=停止
# 指令链三元组格式 (use_control3, commandType, value)
CHARGE_START = (True, "RMT_CHARGE_START_STOP", "1")
CHARGE_STOP = (True, "RMT_CHARGE_START_STOP", "2")
CHARGE_START_STOP_CMD = "RMT_CHARGE_START_STOP"

# 充电限值: control3 + RMT_CHARGE_CUT_OFF_POWER, value=纯百分比字符串（车端限 40-100）
CHARGE_LIMIT_CMD = "RMT_CHARGE_CUT_OFF_POWER"
CHARGE_LIMIT_MIN = 40
CHARGE_LIMIT_MAX = 100

# 预约充电: v3 通道 + BOOKING_CHARGING_SETTINGS（三方 App 同款），
# value = 开关(1开/2关):开始时:开始分:结束时:结束分
BOOKING_CMD = "BOOKING_CHARGING_SETTINGS"
BOOKING_VALUE_ON = "1:{sh}:{sm}:{eh}:{em}"
BOOKING_VALUE_OFF = "2:{sh}:{sm}:{eh}:{em}"

# bmsChargeStatus 枚举
# LS9 v6 车况实测：hvBattery 里【没有】bmsFastPlugOn/bmsSlowPlugOn 字段，插枪状态只能由本状态推断。
# 2026-12-01 HA 历史实测校正（30h 全程插枪未拔）：
#   1 = 慢充中（电流 -9A 左右）
#   3 = 涓流充电 / 充电末端恒压小电流（23:38 电流 -9A→-0.15A、SOC 到 80%、剩余时间归零）
#   5/7 = 静置/枪连未充的细分态（哨兵开启，电流 +0.55A 持续小放电，SOC 缓降）
#   9 = 慢充枪已连接未充电
#   10 = 直流快充中（2026-12-09 真车快充实测）；不属于慢充枪状态。
# 立即充电开关 available：仅慢充枪连接状态 1/2/3/7/9。
BMS_CHARGE_STATUS_LABELS = {
    0: "未充电",
    1: "充电中",
    2: "充电完成",
    3: "涓流充电",
    5: "静置放电",
    7: "静置放电(枪连)",
    8: "充电结束",
    9: "枪已连接未充电",
    10: "快充中",
}

# 正在充电的状态码。1=慢充中，3=涓流充电，10=直流快充中。
BMS_ACTIVE_CHARGE_STATES = {1, 3, 10}
# 直流快充枪已连接：10=快充中，8=实车停止充电后仍插枪。
# 8 目前只有一次真车样本，后续若出现其他快充停充状态需继续补充。
BMS_DC_PLUGGED_STATES = {8, 10}
# 慢充枪已连接的状态码；2=充电完成、7/9=已连接但未充电。
# 10=直流快充中，不能算作慢充枪插枪。
BMS_SLOW_PLUGGED_STATES = {1, 2, 3, 7, 9}
# 充电或任一充电枪连接时保持实时推送，便于及时捕获拔枪。
BMS_PUSH_ACTIVE_STATES = BMS_ACTIVE_CHARGE_STATES | BMS_DC_PLUGGED_STATES | BMS_SLOW_PLUGGED_STATES
# 兼容旧命名；语义统一为“慢充枪已连接”。
BMS_PLUGGED_STATES = BMS_SLOW_PLUGGED_STATES

# 遥控上电（钥匙权限）
REMOTE_START = ("RMT_KEY_VALIDITY", "1:10")

# vehLockingState 枚举
LOCK_STATE_UNLOCKED = 0
LOCK_STATE_LOCKED = 3

# usgMd 整车使用模式（经验值）
USG_MD_LABELS = {
    0: "未知",
    1: "下电",
    2: "预约/整备",
    3: "启动",
}

# 指令结果码
RC_OK = "200"
RC_NET_TIMEOUT = "22185"   # TBox 深睡时常见：指令已排队/延迟执行
RC_INVALID_TOKEN = "22061"
RC_BAD_SIGNATURE = "22064"

# ---------- OTA（2026-12-01 实测备案） ----------
# 只读查询（已验证可用）：watch/android 签名 GET /api/vus/v3/ota/versionContent
#   data: version(当前版本) / otaStatus(4=有待升级) / upgrading / newVersion{taskId,
#         predictHours,predictMinutes} / notice{content,items[]} / versionContent(升级日志链接)
#         / bookTime / otaVersion / otaVersionPrefix / otaVersionPostfix / taskType
# 升级日志：versionContent 链接里的 shareId → POST https://cmc-preview.immotors.com/
#   cmc-arsenal/external/swVersion/queryByShareId  body {"shareId":...}（无需鉴权）
#   data: title / content(HTML) / createdTime / version[] / vehicleModel
# 写操作端点（2026-12-01 官方 App 抓包实测，唯一一次成功提交）：
#   POST /api/vus/v4/ota/operate → 200 success
#   body 字段顺序参与签名，必须严格保持：
#   {"bookTime":0,"controlType":"IMMEDIATELY","taskId":13178423,"vin":"...",
#    "operateDevice":"ANDROID","targetVehGlobalFwVer":"AIOS 2.1.2 (P02MFY0f)"}
#   提交后车况出现 OTA_PROCESSING，versionContent 变 otaStatus=5 + progressing。
PATH_OTA_VERSION_V4 = "/api/vus/v4/ota/versionContent"
PATH_OTA_VERSION = "/api/vus/v3/ota/versionContent"
PATH_OTA_OPERATE = "/api/vus/v4/ota/operate"
OTA_STATUS_PENDING = 4          # otaStatus=4 且 upgrading=false 表示有待升级
OTA_STATUS_PROCESSING = 5       # otaStatus=5 + progressing 表示升级中
OTA_RELEASE_BASE = "https://cmc-preview.immotors.com"
OTA_RELEASE_PATH = "/cmc-arsenal/external/swVersion/queryByShareId"

# 默认轮询间隔（秒）
DEFAULT_SCAN_INTERVAL = 60

# ---------- 账户资产/签到（2026-11-30 实测备案） ----------
# GET /api/csop-unify/home/info → data.rightAccount：
#   points=水晶颗数（对应 csop/crystal 页）、signDays=累计签到天数、
#   needSign=今日是否待签、signUrl=签到 H5、prompt=首页提示文案
# POST /api/csop-unify/user-sign/sign（body {}）→ data.newSignDto.signSuccess=true
#   服务端幂等，重复调用安全；每日签到按钮 daily_sign() 用此端点
# 原石（2026-11-30 已突破，实测 11.72451301 与三方 App/官方页一致）：
#   密钥来源：三方 APK com.immotors.cloud.ImMotorsApiClient（AES/ECB/PKCS5）
#   解密 key = v1wDtdfcXXVqBzxy（data.cipherText → 明文 JSON 自带 resultCode/data）
#   步骤1 POST /app/planet/api/v1/csop/v3/account/list（body {}，紧凑 JSON）
#         → 解密 → data.list 取 type=PERSON 的 accountId
#   步骤2 POST /app/planet/api/v1/csop/v3/lambahead/list
#         body {"pageNum":1,"pageSize":10,"transferType":"","accountId":…,
#               "types":[],"vins":[],"legalFlag":false,"startDate":"","endDate":""}
#         【坑】legalFlag 必须是 JSON 布尔 false，传 0 服务端回「系统维护中」(00000)
#         【坑】body 参与签名且必须无空格紧凑序列化（json.dumps separators）
#         【坑】POST 的 x-original-path 必须传完整 URL（GET 传 path 即可），否则 22064
#         → 解密 → data.lambaheadCount/lambaheadTotal + list（里程开采明细）
