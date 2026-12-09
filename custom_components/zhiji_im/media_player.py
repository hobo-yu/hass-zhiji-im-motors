"""media_player 平台：车机音乐（MQTT music 域，HA 标准媒体控制卡片）。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .proxy import get_vehicle_stores

_LOGGER = logging.getLogger(__name__)

# currentSongChanged.playState：0NONE/1READY/2PLAY/3PAUSE/4STOP/5SEEK/6LOADING/7DESTROYED
PLAY_STATE_MAP = {
    0: MediaPlayerState.IDLE,
    1: MediaPlayerState.IDLE,
    2: MediaPlayerState.PLAYING,
    3: MediaPlayerState.PAUSED,
    4: MediaPlayerState.IDLE,
    5: MediaPlayerState.PLAYING,
    6: MediaPlayerState.PLAYING,
    7: MediaPlayerState.OFF,
}

# 车端原始状态码的中文描述（车端只推数字 playState，无 *_desc 字段）
PLAY_STATE_DESC = {
    0: "无",
    1: "就绪",
    2: "播放中",
    3: "已暂停",
    4: "已停止",
    5: "定位中",
    6: "加载中",
    7: "已销毁",
}

# currentSongChanged.cpId 音源标识（取自官方/三方 App 的映射表）
SOURCE_NAME = {
    "qq": "QQ音乐",
    "wangyiyun": "网易云音乐",
    "ximalaya": "喜马拉雅",
    "imusic": "IM Music",
    "bt_music": "蓝牙",
    "local_music": "U盘",
}

# 动态图标：按音源切换相近的 MDI 图标（卡片左上角、设备页都会跟着变）
SOURCE_ICON = {
    "qq": "mdi:qqchat",
    "wangyiyun": "mdi:music-circle",
    "ximalaya": "mdi:headphones",
    "imusic": "mdi:music",
    "bt_music": "mdi:bluetooth-audio",
    "local_music": "mdi:usb-flash-drive",
}

# 无封面时的兜底图：/config/www/zhiji_im/sources/<key>.svg
SOURCE_LOGO = {
    "qq": "qq",
    "wangyiyun": "wangyiyun",
    "ximalaya": "ximalaya",
    "imusic": "imusic",
    "bt_music": "bt_music",
    "local_music": "local_music",
}
LOGO_BASE = "/local/zhiji_im/sources"


async def async_setup_entry(hass: HomeAssistant, entry, async_add) -> None:
    store = hass.data[DOMAIN][entry.entry_id]

    def _add_for(vstore):
        if vstore.get("link"):
            async_add([ZhijiMediaPlayer(vstore)])

    for vstore in get_vehicle_stores(store):
        _add_for(vstore)
class ZhijiMediaPlayer(MediaPlayerEntity):
    _attr_has_entity_name = True
    _attr_name = "车机音乐"
    _unrecorded_attributes = frozenset({"歌词全文"})
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
    )

    def __init__(self, store: dict):
        self._store = store
        self._link = store["link"]
        self._attr_unique_id = f"{store['vin']}_media_player"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, store["vin"])},
            name="智己汽车",
            manufacturer="IM Motors",
        )
        self._unsub = None
        self._pos_updated = None
        self._last_pos = None

    async def async_added_to_hass(self) -> None:
        self._unsub = self._link.add_listener(self._on_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _on_update(self) -> None:
        pos = self._link.music.get("position_ms")
        if pos != self._last_pos:
            self._last_pos = pos
            self._pos_updated = datetime.now()
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._link.available

    @property
    def state(self) -> MediaPlayerState | None:
        return PLAY_STATE_MAP.get(self._link.music.get("play_state"), MediaPlayerState.IDLE)

    @property
    def media_title(self) -> str | None:
        return self._link.music.get("title")

    @property
    def media_artist(self) -> str | None:
        return self._link.music.get("artist")

    @property
    def media_album_name(self) -> str | None:
        return self._link.music.get("album") or self._link.music.get("collect")

    @property
    def media_image_url(self) -> str | None:
        return self._link.music.get("cover")

    @property
    def icon(self) -> str:
        """按当前音源动态切换 MDI 图标（无音源信息时回落到 mdi:music）。"""
        if self._link.music.get("is_live"):
            return "mdi:radio-tower"
        cp = str(self._link.music.get("cp_id") or "")
        return SOURCE_ICON.get(cp, "mdi:music")

    @property
    def entity_picture(self) -> str | None:
        """有封面就用封面；没有封面时用车机音源的 logo 兜底。

        兜底图放在 /config/www/zhiji_im/sources/，是 512×512 的方形品牌色块，
        媒体卡片铺满背景、设备页小图都能看。
        """
        cover = self._link.music.get("cover")
        if cover:
            return cover
        if self._link.music.get("is_live"):
            return f"{LOGO_BASE}/radio.svg"
        cp = str(self._link.music.get("cp_id") or "")
        key = SOURCE_LOGO.get(cp)
        if key:
            return f"{LOGO_BASE}/{key}.svg"
        return None

    @property
    def media_duration(self) -> int | None:
        dur = self._link.music.get("duration_ms") or 0
        return int(dur / 1000) if dur else None

    @property
    def media_position(self) -> int | None:
        pos = self._link.music.get("position_ms")
        return None if pos is None else int(pos / 1000)

    @property
    def media_position_updated_at(self) -> datetime | None:
        return self._pos_updated

    # ---- 音源（cpId，如 qq→QQ音乐）----
    @property
    def source(self) -> str | None:
        if self._link.music.get("is_live"):
            return "在线电台"
        cp = self._link.music.get("cp_id")
        if not cp:
            return None
        return SOURCE_NAME.get(str(cp), str(cp))

    @property
    def app_name(self) -> str | None:
        """内置媒体卡片第二行取的就是 app_name（未设 media_content_type 时）。

        拼成「歌手 · 音源」，这样卡片上歌手和音源都能看到；纯音源值仍在 source 里。
        """
        src = self.source
        if not src:
            return None
        artist = self._link.music.get("artist")
        return f"{artist} · {src}" if artist else src

    # ---- 音量（车端为整数档位，0~39；HA 侧换算成 0~1）----
    def _vol_range(self) -> tuple[int, int]:
        v = self._link.volume
        try:
            lo = int(v.get("min")) if v.get("min") is not None else 0
            hi = int(v.get("max")) if v.get("max") is not None else 39
        except (TypeError, ValueError):
            lo, hi = 0, 39
        return (lo, hi if hi > lo else lo + 39)

    @property
    def volume_level(self) -> float | None:
        lv = self._link.volume.get("level")
        if lv is None:
            return None
        lo, hi = self._vol_range()
        return max(0.0, min(1.0, (float(lv) - lo) / (hi - lo)))

    @property
    def volume_step(self) -> float:
        lo, hi = self._vol_range()
        return 1.0 / (hi - lo)

    @property
    def extra_state_attributes(self) -> dict:
        lyric_audio_id = self._link.lyric.get("audio_id")
        audio_id = self._link.music.get("audio_id")
        lyric_matches = (
            not lyric_audio_id
            or not audio_id
            or str(lyric_audio_id) == str(audio_id)
        )
        return {
            "audioId": audio_id,
            "歌词全文": self._link.lyric.get("text") if lyric_matches else None,
            "歌词音频ID": lyric_audio_id,
            "车端播放状态码": self._link.music.get("play_state"),
            "车端状态描述": PLAY_STATE_DESC.get(
                self._link.music.get("play_state")
            ) or self._link.music.get("play_state_desc"),
            "所属歌单": self._link.music.get("collect"),
            "音源标识": self._link.music.get("cp_id"),
            "是否直播": self._link.music.get("is_live"),
            "音量档位": self._link.volume.get("level"),
            "音量范围": "%s~%s" % self._vol_range(),
            "MQTT在线": self._link.available,
            "控制链路": self._link.last_via,
        }

    # ---------- 控制 ----------
    async def async_media_play(self) -> None:
        await self._link.async_music_control("resume")

    async def async_media_pause(self) -> None:
        await self._link.async_music_control("pause")

    async def async_media_next_track(self) -> None:
        await self._link.async_music_control("playNext")

    async def async_media_previous_track(self) -> None:
        await self._link.async_music_control("playPrevious")

    async def async_media_seek(self, position: float) -> None:
        await self._link.async_music_seek(int(position))

    async def async_play_media(self, media_type: str, media_id: str, **kwargs) -> None:
        # 车机不支持按 URL 指定曲目，仅做恢复播放（保持 HA 侧调用不报错）
        await self._link.async_music_control("resume")

    async def async_set_volume_level(self, volume: float) -> None:
        lo, hi = self._vol_range()
        target = int(round(lo + max(0.0, min(1.0, float(volume))) * (hi - lo)))
        await self._link.async_set_volume(target)

    async def async_volume_up(self) -> None:
        cur = self._link.volume.get("level")
        base = int(cur) if cur is not None else self._vol_range()[0]
        await self._link.async_set_volume(base + 1)

    async def async_volume_down(self) -> None:
        cur = self._link.volume.get("level")
        base = int(cur) if cur is not None else self._vol_range()[0]
        await self._link.async_set_volume(base - 1)
