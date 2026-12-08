# 更新记录

本地开发使用四段式版本号 `X.Y.Z.N`（如 `1.0.1.3`）：前三位为正式版本，最后一位是本地迭代号。
发布时去掉第四段、把第三位 +1（`1.0.1.N` → `1.0.2`），因此一个正式版本可能包含多个本地迭代的改动，统一汇总到本节。

## v1.0.2（2026-12-08）

> 汇总本地迭代 `1.0.1.1` → `1.0.1.9`。

### 新增

- **空调风向（摆动模式）**：主驾 / 副驾两个温区的 `climate` 实体新增 `swing_mode`，可选「吹面 / 吹脚 / 面+脚 / 脚+除霜 / 除霜 / 面+脚+除霜 / 面+除霜 / 自动」八档，对应车机 `aircondition` 域的 `get/setWindDirection`。前排两个温区共用一套出风口（`position=0`），任一温区调整另一边同步。
  后排风向车端只允许读取：`setWindDirection` 对 `position=09` 返回 `ret=1 other error`（2026-12-08 实测），因此后排不注册摆动模式，只在实体属性里以「风向」只读展示。
- **音乐卡片支持音量调节**：媒体实体新增 `volume_level` / `volume_up` / `volume_down`，对应车机 `volumeChanged` 的 0–39 音量档位（指令为 `{"method":"POST","volume":N}`，`N` 是绝对档位，`value` 字段车机不认）。属性新增「音量档位」「音量范围」。
- **音乐卡片显示音源**：解析 `currentSongChanged` 的 `cpId` 与 `isLive`，新增 `source`（音源名称）属性，以及「音源标识」「是否直播」两个附加属性。
  `app_name` 拼接为「歌手 · 音源」，使 Home Assistant 内置媒体控制卡片的第二行直接显示音源。
  - 音源映射：`qq` → QQ音乐、`wangyiyun` → 网易云音乐、`ximalaya` → 喜马拉雅、`imusic` → IM Music、`bt_music` → 蓝牙、`local_music` → U盘；直播内容显示「在线电台」。
- **音源图标与 logo 兜底**：媒体实体的图标按音源动态切换（QQ 企鹅、音符、耳机、蓝牙、U 盘、电台）；没有专辑封面时，`entity_picture` 回落到 `/local/zhiji_im/sources/<音源>.svg`（512×512 品牌色块），设备页、仪表盘、更多信息都能看到。
- **自定义音乐卡片 `zhiji-music-card`**（`/config/www/zhiji_im/zhiji-music-card.js`）：音源 logo、专辑封面、歌名/歌手、进度拖动、上一首/播放/下一首、音量滑杆。需要手动添加到仪表盘。

### 修复

- 座椅通风实体误用了座椅加热图标，改为 `mdi:car-seat-cooler`（加热仍为 `mdi:car-seat-heater`）。
- **移除「空调温度同步」开关**：该开关原本是 HA 侧对车机同步行为的模拟，但车主确认同步实际完全由车机控制（车机或后座屏都没有独立同步开关给到这条 MQTT 链路），HA 侧模拟既多余也不准确。现已删除开关实体及其设温跟随逻辑，HA 只按所选温区下发单条设温指令，同步与否完全交给车机自身处理。
- **后排空调风向**：重新注册为可写，只给车端实测支持的三档「吹面 / 吹脚 / 自动」（`setWindDirection position=09`；`defrost` 及组合档车端返回 `ret=1` 被拒）。此前误判为后排只能读、不注册摆动模式。

### 内部

- 统一 manifest 元数据：`codeowners`、`dependencies: ["http"]`、`documentation` / `issue_tracker` 指向正式仓库、`requirements` 仅保留 `paho-mqtt`。
- 版本号改为本地四段式 `X.Y.Z.N`，避免本地迭代与正式发布版本混淆。

## v1.0.1

### 新增

- 座椅按摩：四个座位 × 部位 / 模式 / 力度 / 热石，共 25 个实体。
- 车机 MQTT 链路新增加速度、音量、歌词行、超级节能实体。

### 修复

- 按摩开关需要下发数字 `1`，字符串 `"on"` 会被车机拒绝（ret=5）。
- 音量与歌词查询必须使用大写 `GET`。
- 修复实体类继承顺序导致的 MRO 冲突（启动时报 `Cannot create a consistent method resolution order`）。

## v1.0.0

- 首个公开版本：账号登录 / 扫码绑定、车辆状态、门锁 / 车窗 / 空调 / 充电等控制，以及车机 MQTT 本地链路。
- 通过 HACS Action 与 Hassfest 校验。
