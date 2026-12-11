/**
 * 智己车机音乐卡片（zhiji-music-card）
 * 音源 logo + 封面 + 歌名/歌手 + 进度 + 播放控制 + 音量滑杆。
 *
 * 用法：
 *   type: custom:zhiji-music-card
 *   entity: media_player.zhi_ji_qi_che_che_ji_yin_le
 *
 * 音源 logo 由集成写入 entity_picture 兜底，本卡也按 cp_id 单独显示角标。
 */

const LOGO_BASE = "/local/zhiji_im/sources";

const SRC_LOGO = {
  qq: "qq",
  wangyiyun: "wangyiyun",
  ximalaya: "ximalaya",
  imusic: "imusic",
  bt_music: "bt_music",
  local_music: "local_music",
};

const ICON = {
  prev: '<path d="M6 5h2.2v14H6zM20 5v14L9.2 12z"/>',
  next: '<path d="M15.8 5H18v14h-2.2zM4 5v14l10.8-7z"/>',
  play: '<path d="M8 5v14l11-7z"/>',
  pause: '<path d="M6.5 5h3.8v14H6.5zM13.7 5h3.8v14h-3.8z"/>',
  volume:
    '<path d="M4 9h3.2L11 5.5v13L7.2 15H4z"/><path d="M14.4 8.6a4.8 4.8 0 0 1 0 6.8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
};

const fmtTime = (value) => {
  const total = Math.max(0, Math.floor(value || 0));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
};

const parseLrc = (text) => {
  const lines = [];
  const stampRe = /\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]/g;
  for (const raw of String(text || "").split(/\r?\n/)) {
    const stamps = [...raw.matchAll(stampRe)];
    if (!stamps.length) continue;
    const content = raw.replace(stampRe, "").trim();
    if (!content) continue;
    for (const m of stamps) {
      const min = Number(m[1]);
      const sec = Number(m[2]);
      const frac = m[3] ? Number(m[3].padEnd(3, "0").slice(0, 3)) : 0;
      lines.push({ time: min * 60 + sec + frac / 1000, text: content });
    }
  }
  return lines.sort((a, b) => a.time - b.time);
};

class ZhijiMusicCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._seekDragging = false;
    this._volDragging = false;
    this._timer = null;
    this._rendered = false;
    this._lyricText = "";
    this._lyricLines = [];
    this._lyricNodes = [];
    this._activeLyric = -1;
  }

  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error("zhiji-music-card 需要配置 entity");
    }
    this._config = {
      entity: config.entity,
      name: config.name,
      show_lyrics: config.show_lyrics !== false,
    };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const stateObj = hass.states[this._config?.entity];
    if (!stateObj) {
      if (this._root) {
        this._title.textContent = "实体不存在";
        this._sub.textContent = this._config?.entity || "";
      }
      return;
    }
    this._stateObj = stateObj;
    this._update(stateObj);
  }

  connectedCallback() {
    if (!this._timer) {
      this._timer = window.setInterval(() => this._tick(), 1000);
    }
  }

  disconnectedCallback() {
    if (this._timer) {
      window.clearInterval(this._timer);
      this._timer = null;
    }
  }

  getCardSize() {
    return 5;
  }

  static getStubConfig(hass) {
    const ids = Object.keys(hass.states);
    const found =
      ids.find((id) => id.startsWith("media_player.") && id.includes("zhi_ji")) ||
      ids.find((id) => id.startsWith("media_player."));
    return { entity: found || "media_player.zhi_ji_qi_che_che_ji_yin_le" };
  }

  _render() {
    if (this._rendered) return;
    this._rendered = true;

    const root = document.createElement("div");
    root.innerHTML = `
      <style>
        :host { display: block; }
        .card {
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          border-radius: var(--ha-card-border-radius, 12px);
          border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color, transparent));
          padding: 14px 16px 10px;
          box-sizing: border-box;
        }
        .top { display: flex; align-items: center; gap: 12px; }
        .art {
          position: relative; width: 58px; height: 58px; flex: 0 0 58px;
          border-radius: 10px; overflow: visible; background: var(--secondary-background-color, rgba(127,127,127,.12));
        }
        .art img.cover { width: 58px; height: 58px; border-radius: 10px; object-fit: cover; display: block; }
        .art img.badge {
          position: absolute; right: -5px; bottom: -5px; width: 22px; height: 22px;
          border-radius: 6px; border: 2px solid var(--ha-card-background, var(--card-background-color, #fff));
          background: var(--ha-card-background, var(--card-background-color, #fff));
        }
        .meta { flex: 1; min-width: 0; }
        .title {
          font-size: 15px; font-weight: 500; line-height: 1.3;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        .sub {
          font-size: 12px; color: var(--secondary-text-color); margin-top: 3px;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        .seek { margin-top: 12px; }
        input[type="range"] { width: 100%; accent-color: var(--primary-color); margin: 0; }
        .times {
          display: flex; justify-content: space-between; margin-top: 2px;
          font-size: 11px; color: var(--secondary-text-color); font-variant-numeric: tabular-nums;
        }
        .lyrics {
          margin-top: 8px; padding-top: 6px;
          border-top: 1px solid var(--divider-color, rgba(127,127,127,.2));
        }
        .lyrics summary {
          cursor: pointer; list-style: none; font-size: 12px;
          color: var(--secondary-text-color); user-select: none;
        }
        .lyrics summary::-webkit-details-marker { display: none; }
        .lyrics summary::before { content: "▸"; display: inline-block; margin-right: 6px; }
        .lyrics[open] summary::before { content: "▾"; }
        .lyric-list {
          position: relative;
          max-height: 180px; overflow-y: auto; margin-top: 6px;
          padding: 2px 0; scrollbar-width: thin;
        }
        .lyric-line {
          display: block; width: 100%; border: none; border-radius: 6px;
          background: transparent; color: var(--secondary-text-color);
          text-align: center; font-size: 13px; line-height: 1.45;
          padding: 5px 8px; cursor: pointer;
        }
        .lyric-line:hover { background: var(--secondary-background-color, rgba(127,127,127,.1)); }
        .lyric-line.active {
          color: var(--primary-text-color); font-weight: 700; font-size: 15px;
          background: var(--secondary-background-color, rgba(127,127,127,.12));
        }
        .controls { display: flex; align-items: center; gap: 6px; margin-top: 8px; }
        button {
          appearance: none; border: none; background: transparent; color: var(--primary-text-color);
          padding: 0; display: flex; align-items: center; justify-content: center;
          cursor: pointer; border-radius: 50%;
        }
        button.icon-btn { width: 34px; height: 34px; }
        button.icon-btn:hover { background: var(--secondary-background-color, rgba(127,127,127,.12)); }
        button.play-btn {
          width: 42px; height: 42px; background: var(--primary-color);
          color: var(--text-primary-color, #fff); margin: 0 2px;
        }
        button.play-btn:hover { filter: brightness(1.06); }
        svg { display: block; }
        .spacer { flex: 1; }
        .vol { display: flex; align-items: center; gap: 7px; width: 42%; max-width: 170px; }
        .vol svg { color: var(--secondary-text-color); flex: 0 0 auto; }
        .vol input { flex: 1; }
        .offline { font-size: 12px; color: var(--secondary-text-color); }
        .hide { display: none !important; }
      </style>
      <div class="card">
        <div class="top">
          <div class="art"><img class="cover" alt=""><img class="badge hide" alt=""></div>
          <div class="meta">
            <div class="title">未在播放</div>
            <div class="sub"></div>
          </div>
        </div>
        <div class="seek">
          <input class="seekbar" type="range" min="0" max="1000" value="0">
          <div class="times"><span class="cur">0:00</span><span class="dur">0:00</span></div>
        </div>
        <details class="lyrics hide" open>
          <summary>完整歌词</summary>
          <div class="lyric-list"></div>
        </details>
        <div class="controls">
          <button class="icon-btn prev" aria-label="上一首"><svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">${ICON.prev}</svg></button>
          <button class="play-btn play" aria-label="播放/暂停"><svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor">${ICON.play}</svg></button>
          <button class="icon-btn next" aria-label="下一首"><svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">${ICON.next}</svg></button>
          <span class="spacer"></span>
          <div class="vol">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">${ICON.volume}</svg>
            <input class="volbar" type="range" min="0" max="100" value="0" aria-label="音量">
          </div>
        </div>
      </div>`;

    this.shadowRoot.appendChild(root);
    this._root = root;

    const $ = (sel) => root.querySelector(sel);
    this._cover = $(".cover");
    this._badge = $(".badge");
    this._title = $(".title");
    this._sub = $(".sub");
    this._seekbar = $(".seekbar");
    this._cur = $(".cur");
    this._dur = $(".dur");
    this._lyrics = $(".lyrics");
    this._lyricList = $(".lyric-list");
    this._volbar = $(".volbar");
    this._volWrap = $(".vol");
    this._playBtn = $(".play");
    this._playSvg = $(".play svg");

    this._lyrics.addEventListener("toggle", () => {
      if (this._lyrics.open) this._centerActiveLyric();
    });

    $(".prev").addEventListener("click", () =>
      this._call("media_previous_track")
    );
    $(".next").addEventListener("click", () => this._call("media_next_track"));
    this._playBtn.addEventListener("click", () => {
      const playing = this._stateObj?.state === "playing";
      this._call(playing ? "media_pause" : "media_play");
    });

    this._seekbar.addEventListener("input", () => {
      this._seekDragging = true;
      const dur = this._stateObj?.attributes.media_duration || 0;
      this._cur.textContent = fmtTime((Number(this._seekbar.value) / 1000) * dur);
    });
    this._seekbar.addEventListener("change", () => {
      const dur = this._stateObj?.attributes.media_duration || 0;
      const target = (Number(this._seekbar.value) / 1000) * dur;
      this._seekDragging = false;
      this._call("media_seek", { seek_position: Math.round(target) });
    });

    this._volbar.addEventListener("input", () => {
      this._volDragging = true;
    });
    this._volbar.addEventListener("change", () => {
      this._volDragging = false;
      this._call("volume_set", {
        volume_level: Number(this._volbar.value) / 100,
      });
    });
  }

  _call(service, data = {}) {
    if (!this._hass || !this._config) return;
    this._hass.callService("media_player", service, {
      entity_id: this._config.entity,
      ...data,
    });
  }

  _logoFor(attrs) {
    if (attrs["是否直播"]) return `${LOGO_BASE}/radio.svg`;
    const key = SRC_LOGO[attrs["音源标识"]];
    return key ? `${LOGO_BASE}/${key}.svg` : "";
  }

  _setLyrics(attrs, unavailable) {
    const text = attrs["歌词全文"] || "";
    if (text !== this._lyricText) {
      this._lyricText = text;
      this._lyricLines = parseLrc(text);
      this._lyricNodes = [];
      this._activeLyric = -1;
      this._lyricList.replaceChildren();
      for (const line of this._lyricLines) {
        const node = document.createElement("button");
        node.type = "button";
        node.className = "lyric-line";
        node.textContent = line.text;
        node.addEventListener("click", () =>
          this._call("media_seek", { seek_position: Math.round(line.time) })
        );
        this._lyricList.appendChild(node);
        this._lyricNodes.push(node);
      }
      // 新歌词（切歌）默认展开，并延迟把当前播放行滚到正中
      this._lyrics.open = true;
      requestAnimationFrame(() => this._tick());
    }
    const visible = this._config.show_lyrics && !unavailable && this._lyricLines.length > 0;
    this._lyrics.classList.toggle("hide", !visible);
  }

  _centerActiveLyric() {
    const idx = this._activeLyric;
    if (idx < 0 || !this._lyricNodes[idx]) return;
    const node = this._lyricNodes[idx];
    const list = this._lyricList;
    if (!list.clientHeight) return;
    const target = node.offsetTop - list.clientHeight / 2 + node.clientHeight / 2;
    list.scrollTop = Math.max(0, target);
  }

  _updateLyric(pos) {
    if (!this._lyricNodes.length) return;
    let active = -1;
    for (let i = 0; i < this._lyricLines.length; i += 1) {
      if (this._lyricLines[i].time <= pos) active = i;
      else break;
    }
    if (active === this._activeLyric) return;
    if (this._activeLyric >= 0 && this._lyricNodes[this._activeLyric]) {
      this._lyricNodes[this._activeLyric].classList.remove("active");
      this._lyricNodes[this._activeLyric].removeAttribute("aria-current");
    }
    this._activeLyric = active;
    const node = this._lyricNodes[active];
    if (node) {
      node.classList.add("active");
      node.setAttribute("aria-current", "true");
      if (this._lyrics.open) this._centerActiveLyric();
    }
  }

  _update(stateObj) {
    if (!this._root) return;
    const attrs = stateObj.attributes;
    const unavailable = stateObj.state === "unavailable";
    const logo = this._logoFor(attrs);

    let cover = attrs.entity_picture_local || attrs.entity_picture || "";
    if (!cover) cover = logo; // 卡片自身也做一层兜底

    if (cover) {
      if (this._cover.getAttribute("src") !== cover) this._cover.src = cover;
      this._cover.classList.remove("hide");
    } else {
      this._cover.removeAttribute("src");
      this._cover.classList.add("hide");
    }

    // 无封面时封面本身就是音源 logo，不再叠加角标
    const coverIsLogo = cover.includes("/local/zhiji_im/sources/");
    if (logo && !coverIsLogo) {
      if (this._badge.getAttribute("src") !== logo) this._badge.src = logo;
      this._badge.classList.remove("hide");
    } else {
      this._badge.classList.add("hide");
    }

    this._title.textContent = unavailable
      ? "车机离线"
      : attrs.media_title || "未在播放";

    const subParts = [attrs.media_artist, attrs.source].filter(Boolean);
    this._sub.textContent = unavailable
      ? "等待车机重新连接"
      : subParts.join(" · ");

    const playing = stateObj.state === "playing";
    this._playSvg.innerHTML = playing ? ICON.pause : ICON.play;

    const volLevel = attrs.volume_level;
    if (volLevel === null || volLevel === undefined || unavailable) {
      this._volWrap.classList.add("hide");
    } else {
      this._volWrap.classList.remove("hide");
      if (!this._volDragging) {
        this._volbar.value = String(Math.round(Number(volLevel) * 100));
      }
    }

    this._setLyrics(attrs, unavailable);
    this._tick();
  }

  _tick() {
    const stateObj = this._stateObj;
    if (!stateObj || !this._root) return;
    const attrs = stateObj.attributes;
    const dur = Number(attrs.media_duration) || 0;
    let pos = Number(attrs.media_position) || 0;

    if (dur > 0 && stateObj.state === "playing" && attrs.media_position_updated_at) {
      const stamp = new Date(attrs.media_position_updated_at).getTime();
      if (!Number.isNaN(stamp)) pos += (Date.now() - stamp) / 1000;
    }
    pos = Math.max(0, Math.min(pos, dur || pos));

    if (!this._seekDragging) {
      this._seekbar.value = dur > 0 ? String(Math.round((pos / dur) * 1000)) : "0";
      this._cur.textContent = fmtTime(pos);
    }
    this._dur.textContent = fmtTime(dur);
    this._updateLyric(pos);
  }
}

if (!customElements.get("zhiji-music-card")) {
  customElements.define("zhiji-music-card", ZhijiMusicCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "zhiji-music-card")) {
  window.customCards.push({
    type: "zhiji-music-card",
    name: "智己音乐卡片",
    description: "音源 logo、专辑封面、完整歌词、音量滑杆与播放控制",
    preview: false,
  });
}

console.info(
  "%c ZHIZI-MUSIC-CARD %c 1.0.3.2 ",
  "background:#31C27C;color:#fff;border-radius:3px 0 0 3px;padding:2px 4px",
  "background:#333;color:#fff;border-radius:0 3px 3px 0;padding:2px 4px"
);
