# Changelog

Local development uses four-part versions `X.Y.Z.N` (e.g. `1.0.1.3`): the first three parts form the release version, the last part counts local iterations. Publishing drops the fourth part and bumps the third (`1.0.1.N` → `1.0.2`), so a single release may bundle several local iterations.

## v1.0.3 (2026-12-09)

### Added

- **Cloud place name and DC fast-gun entity.** The location sensor now prefers `period.position` from the watch vehicle-status response, falling back to `weatherInfo.city` when unavailable. A separate “快充枪” plug sensor treats observed status `8` as plugged in after charging stops and `10` as fast charging; status `8` is labelled “充电结束”. The raw `bmsChrgSpRsn` stop-reason code is exposed without guessing a GB/T mapping. Local iteration `1.0.2.8`.
- **Navigation details and progress.** Fixed the navigation entity remaining `unknown`, and added total distance, remaining distance, distance driven, remaining time, estimated arrival and route progress. Distances are formatted to `0.1 km`, times are rounded up to whole minutes, and three new sensors expose remaining distance (`km`), remaining time (`min`) and progress (`%`). Destination data is queried with the required uppercase `GET` method. Local iteration `1.0.2.3`.
- **Full lyrics in the custom music card.** The media entity now exposes the complete LRC lyric text returned by the head unit, guarded by `audioId` so lyrics cannot remain attached to the previous track after a song change. `zhiji-music-card` can show a collapsible full-lyrics view with current-line highlighting, automatic scrolling and click-to-seek.

### Fixed

- **Fixed entity icons that failed to render.** The AC/DC icon change in 1.0.2.2 used `mdi:direct-current` / `mdi:alternating-current`, which do not exist in the Material Design Icons library (404) and therefore could not be displayed. They are replaced with the valid `mdi:current-dc` / `mdi:current-ac`. The “快充枪” icon `mdi:ev-plug-ccs` was likewise invalid and is now `mdi:ev-plug-ccs2`. All 62 mdi icons used by the integration were verified individually; the rest are valid. Local iteration `1.0.2.9`.
- **Kept the real-time WebSocket active during DC fast charging.** The channel-activity check only recognized charge status `1`, so fast charging (`10`) and trickle charging (`3`) incorrectly disconnected the official-compatible WebSocket and fell back to slow HTTP polling. It now uses the shared active-charging state set `{1, 3, 10}`. A live probe confirmed `VH0010` vehicle pushes arrive about one second after login during fast charging. Local iteration `1.0.2.7`.
- **Fast-charging status parsing.** Added the real-car fast-charge status code `10` as “快充中”, included it in the active-charging state set, and stopped filtering out `chargingRemainTime` during fast charging. Local iteration `1.0.2.5`.
- **Corrected DC fast-charging and slow-gun semantics.** `bmsOfbdChrgrOtptVol/Crnt` are DC charger output, not V2L discharge. The former V2L voltage/current/power entities are now named “直流快充输出电压/电流/功率” and remain visible during fast charging; the former V2L binary entity is now “直流快充中” (`bmsChargeStatus==10`). The charge-gun entity is now “慢充枪” and no longer treats status `10` as a connected slow gun. The start-charging switch is available only when a slow gun is connected. Local iteration `1.0.2.6`.
- **Air-conditioning controls now follow vehicle state.** MQTT remains the primary link. When MQTT is disconnected and the vehicle is powered off (`usgMd` 1/2), the driver zone can still use cloud `RMT_AC` for power, target temperature and extreme modes. When the vehicle is started, cloud fallback is blocked because it cannot reliably control the car; fan, airflow and rear-zone controls always require MQTT. Local iteration `1.0.2.4`.
- **Restricted controls are visible before use.** Refrigerator and tailgate entities now expose `控制可用` and `不可用原因`, and report no supported features while the vehicle is started. Service calls still fail with a clear “vehicle must be powered off” message. The refrigerator switch also reports the actual `usgMd` and its Chinese usage-mode label correctly.
- **Electrical entity icons now follow AC/DC semantics.** The owner clarified that the vehicle's internal electrical system is DC, while slow charging and V2L discharge are AC. In-car DC entities (state of charge, pack voltage, pack current, battery power, official battery power) now use `mdi:current-dc`; slow-charging entities (charge status, charge limit, start/stop charging) and V2L discharge entities (discharge state, discharge power) now use `mdi:current-ac`. Local iteration `1.0.2.2` (icon names corrected to valid ones in `1.0.2.9`).

## v1.0.2 (2026-12-08)

> Bundles local iterations `1.0.1.1` → `1.0.1.9`.

### Added

- **Air-conditioning airflow direction (swing mode).** All three `climate` zones now expose `swing_mode`, backed by `get/setWindDirection` in the `aircondition` domain. The driver and passenger zones offer eight options — face, foot, face+foot, foot+defrost, defrost, face+foot+defrost, face+defrost, auto — and share one air outlet (`position=0`), so changing either side updates the other. The rear zone exposes only the three values the car actually accepts (`position=09`): face / foot / auto; `defrost` and the combined modes return `ret=1`.
- **Volume control on the media card.** The media player now exposes `volume_level`, `volume_up` and `volume_down`, mapped to the head unit's 0–39 volume steps via `volumeChanged` (`{"method":"POST","volume":N}` — an absolute step number; the `value` field is ignored by the car). New attributes: `音量档位` (volume step) and `音量范围` (volume range).
- **Source (music app) display.** `currentSongChanged.cpId` and `isLive` are parsed into a `source` attribute, plus `音源标识` (raw id) and `是否直播` (live flag). `app_name` is composed as "artist · source" so the built-in media control card shows the source on its second line.
  Mapping: `qq` → QQ Music, `wangyiyun` → NetEase Cloud Music, `ximalaya` → Ximalaya, `imusic` → IM Music, `bt_music` → Bluetooth, `local_music` → USB drive. Live streams are shown as `在线电台` (online radio).
- **Source icon and logo fallback.** The entity icon switches with the source (QQ penguin, music note, headphones, Bluetooth, USB drive, radio tower). When there is no album art, `entity_picture` falls back to `/local/zhiji_im/sources/<source>.svg` (512×512 brand tile), visible on the device page, dashboard and more-info dialog.
- **Custom music card `zhiji-music-card`** (`/config/www/zhiji_im/zhiji-music-card.js`): source logo, album art, title / artist, seek, previous / play / next and a volume slider. Add it to a dashboard manually.

### Fixed

- Seat ventilation entities used the heated-seat icon. They now use `mdi:car-seat-cooler`; heating keeps `mdi:car-seat-heater`.
- **Removed the "air-conditioning temperature sync" switch.** It used to be an HA-side emulation of the car's sync behaviour, but the owner confirmed sync is entirely controlled by the vehicle itself (neither the head unit nor the rear screen exposes a sync switch over this MQTT link), so the HA-side emulation was redundant and inaccurate. The switch entity and its follow-on set-temperature logic are gone; HA now sends a single command for the selected zone and leaves syncing entirely to the car.

### Internal

- Unified manifest metadata: `codeowners`, `dependencies: ["http"]`, `documentation` / `issue_tracker` pointing at the release repository, `requirements` reduced to `paho-mqtt`.
- Switched to four-part local versioning so local iterations no longer collide with release versions.

## v1.0.1

### Added

- Seat massage: position / program / intensity / heat stone for all four seats, 25 entities in total.
- Acceleration, volume, current lyric line and super eco mode over the head unit MQTT link.

### Fixed

- The massage switch requires the number `1`; the string `"on"` is rejected by the car (ret=5).
- Volume and lyric queries must use the uppercase `GET` method.
- Fixed an MRO conflict in the entity classes that aborted setup (`Cannot create a consistent method resolution order`).

## v1.0.0

- First public release: account / QR login, vehicle status, lock / window / climate / charging control, and the local MQTT link to the head unit.
- Passes HACS Action and Hassfest validation.
