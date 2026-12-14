# IM Motors (智己汽车) for Home Assistant

English | [简体中文](README_zh.md)

Brings IM Motors (智己汽车, SAIC) vehicles into Home Assistant: status sensors, climate, fridge, seat heating, door locks, windows, charging and GPS tracking. Everything goes through the vendor's own cloud API, so the entities work with native dashboards and automations.

> **Unofficial integration.** Not affiliated with, endorsed by or supported by IM Motors or SAIC. It talks to the same API the official app uses. Use at your own risk — see the disclaimer below.

Tested on **IM LS9 (2025)**. Other LS-series models on the same platform are expected to work but have not been verified individually. If a field is missing or a command fails on your car, open an issue with the model and what happened.

**Requires** Home Assistant 2026.4 or newer. From 2026.11, HACS ships bundled with Home Assistant as the Marketplace.

## Features

| Platform | Entity | Notes |
| --- | --- | --- |
| climate | Air conditioning | On/off, 16–30 °C target, max cooling / max heating |
| climate | Fridge (climate card) | Home Assistant has no fridge device class, so it is exposed as a thermostat: -20–50 °C, COOL / OFF. Requires the car to be powered off |
| lock | Door lock | Lock / unlock, state read back from the car |
| switch | Sentry mode | Takes effect in about a minute when enabled, about 8 s when disabled |
| switch | Charge now | Available once the cable is plugged in; `is_on` means charging |
| switch | Scheduled charging | Time window is written to the car by the two time entities |
| switch | Steering wheel heating | 0 = off, synced from vehicle status |
| switch | Fridge (switch) | Requires the car to be powered off; state synced from vehicle status |
| switch | Remote power | Start / stop the powertrain remotely |
| switch | Windows (all open / all closed) | On when any window is above 0 % |
| button | Window vent, horn and lights | Separate vent position, and find-my-car |
| number | Charge limit | 40–100 % |
| number | Fridge runtime | 1–48 hours |
| number | Seat heating / ventilation | Driver, passenger, second row left/right (heat + vent), third row left/right (heat only), 0–3 |
| switch | Seat massage, per seat | Driver, passenger, second row left/right. Requires the head unit MQTT link; the massage must be switched on before area, mode or intensity can be set |
| select | Seat massage area | Options follow the seat: full body / back / cushion on the driver and second-row-right seats, upper / lower waist on the passenger and second-row-left seats |
| select | Seat massage mode | Depends on the selected area — back offers mode 5–9, cushion offers mode 1–4, the simplified seats have no modes |
| select | Seat massage intensity | Low / medium / high |
| switch | Heat stone massage, per seat | Independent of the massage switch, requires the head unit MQTT link |
| time | Scheduled charging start / end | Written back to the car |
| cover | Sunshade, front / rear | Position feedback, requires the head unit MQTT link |
| cover | Tailgate | Cloud control; state reporting is delayed |
| media_player | Head unit media | Play / pause / next / previous / seek, requires the head unit MQTT link |
| device_tracker | Vehicle location | Standard GPS tracker, usable in zone / proximity / map cards |
| sensor | Battery, range, interior and exterior temperature, odometer, online state, usage mode and more | Polled every 60 s |
| sensor | Charging state, charging power, pack voltage / current, time to full | Charging related |
| sensor | Tyre pressure ×4, tyre temperature ×4, window position ×4 | Last real-time value is kept when the slow channel has no data |
| sensor | Longitudinal / lateral acceleration | Head unit MQTT push. The zero point is not calibrated, so use it for trends rather than absolute values |
| sensor | Volume level | Head unit MQTT, 0–39 on the tested car |
| sensor | Current lyric line | Head unit MQTT, follows playback position while a song is playing |
| binary_sensor | Super eco mode | Head unit MQTT |
| binary_sensor | Four doors, bonnet, tailgate, charge port flap, V2L output | Open / closed |
| service | `zhiji_im.send_command` | Advanced: send any vehicle command directly |

## Installation

### Option 1: Marketplace / HACS (recommended)

**Home Assistant 2026.11 and newer** (HACS is bundled as the Marketplace):

1. Settings → **Marketplace**. The first visit asks you to connect a GitHub account.
2. Top right → **Add from link**, paste `https://github.com/hobo-yu/hass-zhiji-im-motors`, choose type **Integration**, then add it.
3. Open the entry and install. Restart Home Assistant if prompted, then go to Settings → Devices & services → Add integration.

**Home Assistant 2026.10 and older** (standalone HACS):

1. HACS → menu in the top right → **Custom repositories**, paste the same URL, category **Integration**.
2. Search for "智己汽车", install, then restart Home Assistant.

### Option 2: Manual

Copy the whole `custom_components/zhiji_im/` directory into `config/custom_components/` on your Home Assistant instance and restart.

## Adding the integration

Settings → Devices & services → Add integration → search for "智己汽车", then pick one of three ways to authenticate:

| Method | Notes |
| --- | --- |
| **Scan a QR code in the IM Motors app** (recommended) | Home Assistant shows a QR code, you scan it with the IM Motors app and confirm there. It registers as a separate device session and **does not sign you out of the phone app** |
| Phone number + SMS code | Simplest, but **it signs the phone app out**; you have to log in again afterwards |
| Paste an access token | Paste a token you obtained yourself, together with the VIN |

After signing in, the integration lists every vehicle on the account. You can select more than one — a single config entry manages several cars, each as its own device.

### Three things to know

- **Do not delete the `HomeAssistant` device from the "Smart devices (watch)" list in the IM Motors app.** It is the binding this integration uses to renew its token. Once it is gone, the token cannot be renewed and Home Assistant raises a "reauthentication required" repair. To recover, run the reauthentication from **Settings → System → Repairs**; you do not need to delete the config entry.
- The device name shown in the app after scanning: `HomeAssistant` on first setup, and `HA-TmpBind` during **reauthentication**. The temporary device is expected — once verification succeeds the integration removes it and binds `HomeAssistant` again. If a flow is interrupted and `HA-TmpBind` is left behind, it is cleaned up on the next start.
- The token renews itself; there is nothing to maintain. Reauthentication is only needed if you removed the bound device in the app, or the binding expired after a long time offline.

## Data refresh

- Status is polled every 60 s by default (adjustable in the options).
- While charging, with the car on, or while driving, the integration subscribes to the vendor's real-time push channel and updates within seconds. It disconnects when the car is off and not charging, leaving only polling, to keep traffic and cloud load low.
- Command results come back over the same push channel, so there is no need to wait for the next poll.

## Optional: head unit MQTT link

When the car and Home Assistant are on the same network, enter the head unit IP in the options and MQTT becomes the primary link with millisecond latency, with the cloud used as a fallback. The sunshade, media player and seat massage entities only become available once this is filled in; leave it empty to use the cloud only.

You can enter **multiple candidate IPs** (separated by spaces or commas, so it works on a phone keyboard), plus built-in fallbacks `immotors.lan` and `192.168.100.1`. The integration reads each head unit's VIN and dynamically assigns every address to the matching car: an address that switches cars is re-bound automatically, when several addresses report the same car the lowest-latency one wins, and cars with no match disconnect and fall back to the cloud. In multi-car setups each car connects independently without consuming extra head-unit slots, so no per-car configuration is needed.

## Optional: custom music card

The repository's `www/zhiji_im/` directory contains a custom music card (`zhiji-music-card.js`) and per-source logos (`sources/*.svg` — QQ Music, NetEase Cloud, Ximalaya, IM Music, Bluetooth, USB, online radio) used as a fallback when a track has no cover art. Requires the head unit MQTT link.

To install, copy the whole `www/zhiji_im/` directory into your HA config folder so it ends up at `/config/www/zhiji_im/`, then add `/local/zhiji_im/zhiji-music-card.js?v=2` as a JavaScript Module resource under Settings → Dashboards → Resources. Add a manual card of type `custom:zhiji-music-card` with an `entity`. The built-in media card already shows source and volume; this card just combines cover, seek bar and volume slider in one place.

## Optional: bridge ESPHome devices

The options flow can bridge entities from an ESPHome device (for example a DIY charge port flap controller) into this integration as child entities, with entity picking and display name overrides. It is a Home Assistant side proxy and does not touch the device's own automations.

## Services

`zhiji_im.send_command` sends a vehicle command directly. It is restricted to **admin users** and requires a `vin` parameter to select the target car (a config entry can manage several vehicles). See Developer tools → Services for the full parameter list.

## Known limitations

- Fridge control requires the **car to be powered off**; the vehicle rejects it while running.
- Locking is rejected by the car's safety policy when someone is sitting in the driver's seat. There is no way around it.
- Tailgate and charge port flap states are reported by the TBox and arrive seconds to tens of seconds late.
- Commands are queued or delayed while the car is in deep sleep; the integration wakes the TBox first.
- Seat massage, heat stone, acceleration, volume, lyric line and super eco mode only work over the head unit MQTT link — the cloud API has no counterpart for them. When the car is not on the same network, those entities show as unavailable.

## FAQ

**All entities suddenly unavailable?**
Almost always an expired token. Check Settings → System → Repairs for an authentication issue and reauthenticate there. Entities and history are kept.

**An extra `HA-TmpBind` device showed up after reauthenticating?**
The previous flow was interrupted. It is removed on the next start, or you can delete it in the app — but **do not delete the `HomeAssistant` one**.

**How do I use several cars?**
Select them all when adding the entry; each car becomes its own device. The head-unit MQTT link accepts multiple candidate IPs and assigns each address to the matching car by VIN; leave it empty to use the cloud for all cars.

## Privacy

- The token and account details are stored only in your own Home Assistant configuration (`.storage/core.config_entries`) and are never uploaded anywhere else.
- Every request goes directly to the vendor's own domains, exactly like the official app. The author collects no data.

## Disclaimer

This project is for learning and research. It is not affiliated with, authorised by or endorsed by IM Motors or SAIC. Using it may violate the terms of service, and it may stop working when the vendor changes its API. Assess the risk yourself; you are responsible for any consequences. Vehicle control is safety relevant — do not operate it remotely unattended or in unsafe situations.

## License

MIT
