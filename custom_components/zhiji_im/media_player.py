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
    _attr_icon = "mdi:music"
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.PLAY_MEDIA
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

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "audioId": self._link.music.get("audio_id"),
            "车端播放状态码": self._link.music.get("play_state"),
            "车端状态描述": PLAY_STATE_DESC.get(
                self._link.music.get("play_state")
            ) or self._link.music.get("play_state_desc"),
            "所属歌单": self._link.music.get("collect"),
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
