# Changelog

Local development uses four-part versions `X.Y.Z.N` (e.g. `1.0.1.3`): the first three parts form the release version, the last part counts local iterations. Publishing drops the fourth part and bumps the third (`1.0.1.N` → `1.0.2`), so a single release may bundle several local iterations.

## v1.0.2 (2026-12-08)

> Bundles local iterations `1.0.1.1` → `1.0.1.9`.

### Added

- **Air-conditioning airflow direction (swing mode).** The driver and passenger `climate` entities now expose `swing_mode` with eight options — face, foot, face+foot, foot+defrost, defrost, face+foot+defrost, face+defrost, auto — backed by `get/setWindDirection` in the `aircondition` domain. Both front zones share one air outlet (`position=0`), so changing either side updates the other.
  The rear zone is read-only: `setWindDirection` returns `ret=1 other error` for `position=09` (measured 2026-12-08), so it does not register swing mode and only shows the current direction as a read-only `风向` attribute.
- **Volume control on the media card.** The media player now exposes `volume_level`, `volume_up` and `volume_down`, mapped to the head unit's 0–39 volume steps via `volumeChanged` (`{"method":"POST","volume":N}` — an absolute step number; the `value` field is ignored by the car). New attributes: `音量档位` (volume step) and `音量范围` (volume range).
- **Source (music app) display.** `currentSongChanged.cpId` and `isLive` are parsed into a `source` attribute, plus `音源标识` (raw id) and `是否直播` (live flag). `app_name` is composed as "artist · source" so the built-in media control card shows the source on its second line.
  Mapping: `qq` → QQ Music, `wangyiyun` → NetEase Cloud Music, `ximalaya` → Ximalaya, `imusic` → IM Music, `bt_music` → Bluetooth, `local_music` → USB drive. Live streams are shown as `在线电台` (online radio).
- **Source icon and logo fallback.** The entity icon switches with the source (QQ penguin, music note, headphones, Bluetooth, USB drive, radio tower). When there is no album art, `entity_picture` falls back to `/local/zhiji_im/sources/<source>.svg` (512×512 brand tile), visible on the device page, dashboard and more-info dialog.
- **Custom music card `zhiji-music-card`** (`/config/www/zhiji_im/zhiji-music-card.js`): source logo, album art, title / artist, seek, previous / play / next and a volume slider. Add it to a dashboard manually.

### Fixed

- Seat ventilation entities used the heated-seat icon. They now use `mdi:car-seat-cooler`; heating keeps `mdi:car-seat-heater`.
- **Removed the "air-conditioning temperature sync" switch.** It used to be an HA-side emulation of the car's sync behaviour, but the owner confirmed sync is entirely controlled by the vehicle itself (neither the head unit nor the rear screen exposes a sync switch over this MQTT link), so the HA-side emulation was redundant and inaccurate. The switch entity and its follow-on set-temperature logic are gone; HA now sends a single command for the selected zone and leaves syncing entirely to the car.
- **Rear air-conditioning airflow direction** is writable again, exposing only the three values the car actually accepts (`setWindDirection position=09`): face / foot / auto. `defrost` and the combined modes return `ret=1`. Previously it was wrongly registered as read-only.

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
