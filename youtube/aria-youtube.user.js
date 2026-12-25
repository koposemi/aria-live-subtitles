// ==UserScript==
// @name         ARIA 영상 자막
// @namespace    aria-subtitles
// @version      3.7.0
// @description  재생 중인 영상의 음성을 자막 서버가 일본어 인식·한국어 번역하고, 재생 위치에 맞춰 영상 위에 표시합니다.
// @match        https://m.youtube.com/*
// @match        https://www.youtube.com/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @connect      127.0.0.1
// @connect      localhost
// @connect      __ARIA_CONNECT_HOST__
// ==/UserScript==
//
// 다른 영상 사이트에서도 쓰려면 위에 "// @match https://사이트주소/*" 줄을 추가하세요.
// DRM 보호 영상(넷플릭스 등)은 안 됩니다.

(function () {
  "use strict";

  // ------------------------------------------------------------------ settings
  // The server fills these in when the script is installed from /aria.user.js.
  const INSTALLED_SERVER = "__ARIA_SERVER__";
  const INSTALLED_TOKEN = "__ARIA_TOKEN__";

  const store = {
    get(k, d) { try { return typeof GM_getValue === "function" ? GM_getValue(k, d) : (JSON.parse(localStorage.getItem("aria_" + k)) ?? d); } catch (e) { return d; } },
    set(k, v) { try { if (typeof GM_setValue === "function") GM_setValue(k, v); else localStorage.setItem("aria_" + k, JSON.stringify(v)); } catch (e) { /* ignore */ } },
  };
  const placeholder = (v) => !v || v.startsWith("__ARIA_");
  let SERVER = store.get("server", "") || (placeholder(INSTALLED_SERVER) ? "http://127.0.0.1:8765" : INSTALLED_SERVER);
  let TOKEN = store.get("token", "") || (placeholder(INSTALLED_TOKEN) ? "" : INSTALLED_TOKEN);
  // Display mode: 0 = 한국어, 1 = 일본어+한국어. On/off is the round button on the video.
  let mode = store.get("mode", 0);
  let enabled = store.get("enabled", true);
  let scale = store.get("scale", 1.0);

  if (typeof GM_registerMenuCommand === "function") {
    GM_registerMenuCommand("자막 서버 주소 설정", () => {
      const v = prompt("자막 서버 주소 (예: http://192.168.0.10:8765)", SERVER);
      if (v) { SERVER = v.trim().replace(/\/+$/, ""); store.set("server", SERVER); }
      const t = prompt("접속 토큰 (이 기기의 서버면 비워두세요)", TOKEN);
      if (t !== null) { TOKEN = t.trim(); store.set("token", TOKEN); }
    });
    GM_registerMenuCommand("일본어 같이 보기 켬/끔", switchMode);
    GM_registerMenuCommand("자막 크게", () => { scale = Math.min(2.5, scale + 0.15); store.set("scale", scale); });
    GM_registerMenuCommand("자막 작게", () => { scale = Math.max(0.5, scale - 0.15); store.set("scale", scale); });
  }

  // ------------------------------------------------------------------ HTTP
  const gmRequest = (typeof GM !== "undefined" && GM && GM.xmlHttpRequest) ? GM.xmlHttpRequest.bind(GM)
    : (typeof GM_xmlhttpRequest === "function" ? GM_xmlhttpRequest : null);

  // Servers to try: the one the script was installed from (Wi-Fi address when installed over
  // Wi-Fi) and this device's own 127.0.0.1. The one that answers is used.
  const LOCAL_SERVER = "http://127.0.0.1:8765";
  function serverList() { return [...new Set([SERVER, LOCAL_SERVER])]; }
  let serverIdx = 0;

  async function api(query) {
    const list = serverList();
    let lastError;
    for (let i = 0; i < list.length; i++) {
      const idx = (serverIdx + i) % list.length;
      try {
        const d = await getJSON(`${list[idx]}/subs?${query}`);
        if (idx !== serverIdx) serverIdx = idx;
        return d;
      } catch (e) {
        lastError = e;
      }
    }
    throw lastError || new Error("offline");
  }

  function getJSON(url) {
    return new Promise((resolve, reject) => {
      if (!gmRequest) {
        fetch(url, { cache: "no-store" }).then((r) => r.json()).then(resolve, reject);
        return;
      }
      gmRequest({
        method: "GET", url, timeout: 4000,   // short: an unreachable Wi-Fi server falls back to 127.0.0.1 quickly
        onload: (r) => { try { resolve(JSON.parse(r.responseText)); } catch (e) { reject(e); } },
        onerror: () => reject(new Error("network")),
        ontimeout: () => reject(new Error("timeout")),
      });
    });
  }

  // ------------------------------------------------------------------ page helpers
  const isYouTube = /(^|\.)youtube\.com$/.test(location.hostname);

  function findVideo() {
    if (isYouTube) {
      const v = document.querySelector("#movie_player video, video.html5-main-video, .html5-video-player video");
      if (v) return v;
    }
    let best = null, area = 0;
    for (const v of document.querySelectorAll("video")) {
      const r = v.getBoundingClientRect();
      if (r.width * r.height > area && (v.duration || 0) > 20) { best = v; area = r.width * r.height; }
    }
    return best;
  }

  function pageKeyUrl() {
    if (isYouTube) {
      const u = new URL(location.href);
      const id = u.searchParams.get("v") || (u.pathname.match(/^\/(?:shorts|live|embed)\/([A-Za-z0-9_-]{11})/) || [])[1];
      return id ? `https://www.youtube.com/watch?v=${id}` : null;
    }
    return location.href.split("#")[0];
  }

  function adPlaying() {
    return !!document.querySelector(".ad-showing, .ad-interrupting");
  }

  // ------------------------------------------------------------------ stream detection
  // Sites yt-dlp doesn't know still work if the server gets the stream the player is playing.
  // The script starts at document-start so it sees the player's first requests.
  const HLS_RE = /\.m3u8(?:[?#]|$)/i;
  const FILE_RE = /\.(?:mp4|m4v|webm|mov|mkv|m4a|mp3|aac|ogg|opus)(?:[?#]|$)/i;
  const seen = [];   // {url, at, hls}; at = when the page last asked for it
  function noteMedia(url, at) {
    if (isYouTube || typeof url !== "string" || !/^https?:\/\//i.test(url)) return;
    const hls = HLS_RE.test(url);
    if (!hls && !FILE_RE.test(url)) return;
    if (serverList().some((s) => url.startsWith(s + "/subs?"))) return;   // our own requests
    const known = seen.find((m) => m.url === url);
    if (known) { known.at = Math.max(known.at, at); return; }
    seen.push({ url, at, hls });
    if (seen.length > 200) seen.shift();
  }
  if (!isYouTube) {
    try { performance.setResourceTimingBufferSize(5000); } catch (e) { /* ignore */ }
    try {
      new PerformanceObserver((list) => list.getEntries().forEach((e) => noteMedia(e.name, e.startTime)))
        .observe({ type: "resource", buffered: true });
    } catch (e) { /* older browser: scanned in mediaUrl() */ }
  }
  let mediaSince = 0;   // only streams loaded for the current page/video
  const wrongMedia = new Set();   // streams the server found to be other clips (previews, ads)

  // Which video the subtitles are for. Normally the page address; but a page can change its
  // address while the same video plays on, and then the video keeps its subtitles.
  const srcOf = (video) => video.currentSrc || video.src || "";
  let lastUrl = null, urlChangedAt = 0;      // address changes without a page load
  let playingSrc = "", playingSince = 0;     // source the current subtitles are for
  function pageAddress() {
    const key = pageKeyUrl();
    if (key !== lastUrl) { if (lastUrl !== null) urlChangedAt = performance.now(); lastUrl = key; }
    return key;
  }
  function videoKey(video) {
    const key = pageAddress();
    if (isYouTube || !key || !currentKey || key === currentKey) return key;
    // The source was there well before the address changed: not a new video's.
    return playingSrc && srcOf(video) === playingSrc && urlChangedAt - playingSince > 5000 ? currentKey : key;
  }

  function mediaUrl(video) {
    if (isYouTube || !video) return "";
    const src = srcOf(video);
    if (/^https?:\/\//i.test(src)) return src;   // plain file, or native HLS
    try { performance.getEntriesByType("resource").forEach((e) => noteMedia(e.name, e.startTime)); } catch (e) { /* ignore */ }
    const fresh = seen.filter((m) => m.at >= mediaSince && !wrongMedia.has(m.url));
    // A player loads its master playlist first, then variant/segment playlists.
    const hls = fresh.filter((m) => m.hls);
    const named = hls.find((m) => /master|playlist|index|manifest/i.test(m.url));
    if (named) return named.url;
    if (hls.length) return hls[0].url;
    const files = fresh.filter((m) => !m.hls);
    return files.length ? files[files.length - 1].url : "";
  }

  // ------------------------------------------------------------------ overlay
  const root = document.createElement("div");
  root.id = "aria-subs-root";
  root.style.cssText = "position:fixed;left:0;top:0;width:0;height:0;pointer-events:none;z-index:2147483647;";
  const line = document.createElement("div");
  line.style.cssText = [
    // width:max-content: an absolutely placed box at left:50% would otherwise shrink to
    // the right half of the video and wrap every few words.
    "position:absolute;left:50%;transform:translateX(-50%);width:max-content;max-width:92%;text-align:center;",
    "color:#fff;font-weight:600;line-height:1.35;white-space:pre-wrap;word-break:keep-all;",
    "text-shadow:0 0 3px #000,0 0 3px #000,1px 1px 2px #000;",
    "background:rgba(0,0,0,.45);border-radius:6px;padding:.15em .5em;display:none;",
    "font-family:'Noto Sans KR','Apple SD Gothic Neo','Malgun Gothic',sans-serif;",
  ].join("");
  const ja = document.createElement("div");
  ja.style.cssText = "font-size:.72em;opacity:.85;font-weight:500;";
  const ko = document.createElement("div");
  line.append(ja, ko);
  const badge = document.createElement("div");
  badge.style.cssText = [
    "position:absolute;left:8px;top:8px;pointer-events:auto;cursor:pointer;user-select:none;",
    "font:600 12px/1.3 sans-serif;color:#fff;background:rgba(0,0,0,.6);border-radius:12px;",
    "padding:4px 9px;max-width:80%;-webkit-tap-highlight-color:transparent;",
  ].join("");
  // ON/OFF button: right edge of the video, away from the player's own controls.
  const toggle = document.createElement("div");
  toggle.style.cssText = [
    "position:absolute;right:6px;top:50%;transform:translateY(-50%);width:46px;height:46px;",
    "border-radius:50%;display:flex;align-items:center;justify-content:center;text-align:center;",
    "font:700 11px/1.15 sans-serif;color:#fff;pointer-events:auto;cursor:pointer;user-select:none;",
    "-webkit-tap-highlight-color:transparent;opacity:.6;border:2px solid rgba(255,255,255,.7);",
  ].join("");
  // Drawn on every frame: write to the page only when the text changes.
  function setText(el, text) { if (el.textContent !== text) el.textContent = text; }
  function paintToggle() {
    toggle.textContent = "";
    toggle.append("자막", document.createElement("br"), enabled ? "ON" : "OFF");
    toggle.style.background = enabled ? "rgba(30,140,60,.75)" : "rgba(60,60,60,.75)";
  }
  paintToggle();
  root.append(line, badge, toggle);

  let status = { status: "idle", message: "" };
  let shownSubs = false;   // subtitles appeared for this video: no more progress messages
  let badgeHideAt = 0;

  badge.addEventListener("click", (ev) => {
    ev.stopPropagation();
    ev.preventDefault();
    if (status.status === "error" || status.status === "skipped") {
      retryNext = true; askNow(); badgeText("다시 시도 중…"); return;
    }
    switchMode();
  }, true);
  function switchMode() {
    mode = (mode + 1) % 2;
    store.set("mode", mode);
    badgeText(["자막: 한국어", "자막: 일본어+한국어"][mode], 2500);
  }

  // Keep taps on the button from reaching the player (which would pause/seek).
  for (const type of ["pointerdown", "pointerup", "touchstart", "touchend", "mousedown", "mouseup", "dblclick"]) {
    toggle.addEventListener(type, (ev) => { ev.stopPropagation(); }, true);
  }
  toggle.addEventListener("click", (ev) => {
    ev.stopPropagation();
    ev.preventDefault();
    enabled = !enabled;
    store.set("enabled", enabled);
    paintToggle();
    if (enabled) {
      askNow();               // fetch subtitles right away
      // Off and on again on a video skipped for its language: make subtitles anyway.
      if (status.status === "skipped" && pageKeyUrl() === currentKey) retryNext = true;
      badgeText("자막 켬", 1500);
    } else {
      stopServerWork();
      badgeText("자막 끔", 1500);
    }
  }, true);

  // ------------------------------------------------------------------ show buttons on tap
  // The ON/OFF and speed buttons stay out of the picture, like a player's own controls: they
  // appear when the picture is tapped (and while paused) and fade away after a few seconds.
  const CONTROLS_SHOW_MS = 3200;   // then fade out in 0.2 s
  let controlsUntil = performance.now() + CONTROLS_SHOW_MS;     // also shown when the video appears
  const showControls = () => { controlsUntil = performance.now() + CONTROLS_SHOW_MS; };
  for (const type of ["pointerdown", "touchstart", "mousemove"]) {
    document.addEventListener(type, (ev) => {
      const video = findVideo();
      if (!video) return;
      const r = video.getBoundingClientRect();
      const p = ev.touches && ev.touches[0] ? ev.touches[0] : ev;
      if (p.clientX >= r.left && p.clientX <= r.right && p.clientY >= r.top && p.clientY <= r.bottom) showControls();
    }, { capture: true, passive: true });
  }
  document.addEventListener("pause", showControls, true);
  document.addEventListener("play", showControls, true);
  function paintControls(video) {
    const show = performance.now() < controlsUntil || !!video.paused || (g && g.state !== "pending");
    for (const el of [toggle, rateBtn]) {
      el.style.transition = show ? "opacity .15s" : "opacity .2s";
      el.style.opacity = show ? ".75" : "0";
      el.style.pointerEvents = show ? "auto" : "none";    // hidden buttons can't be hit by accident
    }
  }

  // ------------------------------------------------------------------ touch gestures
  // Like Samsung Internet's video player, on any site except YouTube (which has its own):
  //   - drag left/right on the picture: move through the video (applied when you let go);
  //   - press and hold: 2x while held;
  //   - the speed button under the subtitle ON/OFF button: 1x > 1.25x > 1.5x > 1.75x > 2x.
  // Only the middle of the picture reacts, so the player's own control bar keeps working.
  const SEEK_SPAN_SEC = 120;     // dragging across the whole picture moves this many seconds
  const HOLD_MS = 450, HOLD_RATE = 2;
  const RATES = [1, 1.25, 1.5, 1.75, 2];
  const rateBtn = document.createElement("div");
  rateBtn.style.cssText = [
    "position:absolute;right:6px;top:calc(50% + 31px);width:46px;height:28px;border-radius:14px;",
    "display:flex;align-items:center;justify-content:center;font:700 12px/1 sans-serif;color:#fff;",
    "pointer-events:auto;cursor:pointer;user-select:none;-webkit-tap-highlight-color:transparent;",
    "opacity:.6;border:2px solid rgba(255,255,255,.7);background:rgba(60,60,60,.75);",
  ].join("");
  rateBtn.textContent = "1x";
  root.append(rateBtn);
  for (const type of ["pointerdown", "pointerup", "touchstart", "touchend", "mousedown", "mouseup", "dblclick"]) {
    rateBtn.addEventListener(type, (ev) => { ev.stopPropagation(); }, true);
  }
  rateBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    ev.preventDefault();
    const video = findVideo();
    if (!video) return;
    const i = RATES.findIndex((r) => Math.abs(r - video.playbackRate) < 0.01);
    video.playbackRate = RATES[(i + 1) % RATES.length];
  }, true);
  document.addEventListener("ratechange", () => {
    const v = findVideo();
    if (v) rateBtn.textContent = (Math.round(v.playbackRate * 100) / 100) + "x";
  }, true);

  const fmtTime = (s) => {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = s % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(sec).padStart(2, "0");
  };
  let g = null;   // the touch being followed: { x, y, start, rate, state, timer, target, w }
  function endGesture(apply) {
    if (!g) return;
    clearTimeout(g.timer);
    const video = findVideo();
    if (video) {
      if (g.state === "hold" || g.held) video.playbackRate = g.rate;
      if (g.state === "seek" && apply) video.currentTime = g.target;
    }
    if (g.state === "hold") badgeHideAt = 0;   // remove the "2x while held" note
    g = null;
  }
  if (!isYouTube) {
    window.addEventListener("touchstart", (ev) => {
      endGesture(false);
      const video = findVideo();
      if (!video || ev.touches.length !== 1 || adPlaying()) return;
      const t = ev.touches[0], r = video.getBoundingClientRect();
      if (t.clientX < r.left || t.clientX > r.right || t.clientY < r.top || t.clientY > r.bottom) return;   // outside the picture
      if (t.clientY > r.bottom - Math.min(70, r.height * 0.15)) return;                                    // the player's own seek bar
      if (root.contains(ev.target)) return;
      g = { x: t.clientX, y: t.clientY, start: video.currentTime, rate: video.playbackRate,
            state: "pending", target: video.currentTime, w: Math.max(200, r.width) };
      g.timer = setTimeout(() => {
        if (g && g.state === "pending") {
          g.state = "hold";
          video.playbackRate = HOLD_RATE;
          badgeText(HOLD_RATE + "배속 (누르는 동안)", 3600000);
        }
      }, HOLD_MS);
    }, { capture: true, passive: true });

    window.addEventListener("touchmove", (ev) => {
      if (!g || ev.touches.length !== 1) return;
      const t = ev.touches[0], dx = t.clientX - g.x, dy = t.clientY - g.y;
      if (g.state === "pending") {
        if (Math.abs(dx) < 14 && Math.abs(dy) < 14) return;
        if (Math.abs(dx) > Math.abs(dy) * 1.5) { clearTimeout(g.timer); g.state = "seek"; }
        else { endGesture(false); return; }          // vertical: let the page scroll
      }
      if (g.state === "hold") {
        ev.preventDefault(); ev.stopPropagation();
        // dragging sideways while holding: keep 2x and seek from here
        if (Math.abs(dx) < 14 || Math.abs(dx) < Math.abs(dy) * 1.5) return;
        const hv = findVideo();
        if (!hv) { endGesture(false); return; }
        g.state = "seek"; g.held = true; g.x = t.clientX; g.start = hv.currentTime; g.target = g.start;
        return;
      }
      const video = findVideo();
      if (!video) { endGesture(false); return; }
      ev.preventDefault();
      ev.stopPropagation();
      const dur = video.duration || 0;
      g.target = Math.min(Math.max(0, g.start + dx / g.w * SEEK_SPAN_SEC), dur > 0 ? Math.max(0, dur - 1) : 1e9);
      const diff = Math.round(g.target - g.start);
      badgeText((diff >= 0 ? "▶▶ +" : "◀◀ ") + diff + "초  " + fmtTime(g.target), 1500);
    }, { capture: true, passive: false });

    const finish = (ev) => {
      if (!g) return;
      const moved = g.state !== "pending";
      const wasHold = g.state === "hold" || !!g.held;
      endGesture(ev.type === "touchend");
      if (moved) {
        ev.preventDefault();           // not a tap: keep the player from pausing
        ev.stopPropagation();
        badgeText(wasHold ? "원래 속도" : "이동", 800);
      }
    };
    window.addEventListener("touchend", finish, { capture: true, passive: false });
    window.addEventListener("touchcancel", finish, { capture: true, passive: false });
  } else {
    rateBtn.style.display = "none";
  }

  // Tell the server to stop working on this video now (it would otherwise go on
  // for up to a minute after the last request).
  function stopServerWork() {
    const key = currentKey || pageKeyUrl();
    if (!key) return;
    const q = new URLSearchParams({ url: key, off: "1" });
    if (TOKEN) q.set("k", TOKEN);
    if (navigator.maxTouchPoints > 0 || "ontouchstart" in window) q.set("touch", "1");
    api(q.toString()).catch(() => {});
  }

  function badgeText(text, holdMs) {
    setText(badge, "ARIA · " + text);
    badge.style.display = "block";
    badgeHideAt = holdMs ? performance.now() + holdMs : 0;
  }

  function mountPoint(video) {
    const fs = document.fullscreenElement || document.webkitFullscreenElement;
    if (fs && fs !== video && fs.contains(video)) return fs;
    return document.documentElement;
  }

  // ------------------------------------------------------------------ cues
  let cues = [];          // sorted by s
  let cueWindow = null;   // [lo, hi] the server sent
  let currentKey = null;
  let retryNext = false;
  const hasSubs = (t) => (status.covered || []).some(([a, b]) => a <= t + 0.5 && t < b);

  function cueAt(t) {
    let lo = 0, hi = cues.length - 1, found = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (cues[mid].s <= t) { found = mid; lo = mid + 1; } else hi = mid - 1;
    }
    if (found < 0) return null;
    const c = cues[found];
    return t < c.e + 0.35 ? c : null;   // hold briefly so short gaps don't flicker
  }

  function render() {
    const video = findVideo();
    // "disabled": the server does not serve this browser (desktop): show nothing at all.
    if (!video || status.status === "disabled") { root.style.display = "none"; return; }
    const key = videoKey(video);
    if (!key) { root.style.display = "none"; return; }   // not a video page
    const parent = mountPoint(video);
    if (root.parentNode !== parent) parent.appendChild(root);
    const r = video.getBoundingClientRect();
    if (r.width < 50 || r.height < 30) { root.style.display = "none"; return; }
    root.style.display = "block";
    root.style.left = r.left + "px";
    root.style.top = r.top + "px";
    root.style.width = r.width + "px";
    root.style.height = r.height + "px";

    // The picture inside the element (players often letterbox it, e.g. a tall portrait
    // player with black bars): size and place the text by the picture, not the element.
    let ph = r.height, below = 0;
    if (video.videoWidth && video.videoHeight) {
      const s = Math.min(r.width / video.videoWidth, r.height / video.videoHeight);
      ph = video.videoHeight * s;
      below = (r.height - ph) / 2;   // black bar under the picture
    }
    const size = Math.max(15, Math.min(40, ph * 0.065)) * scale;
    line.style.fontSize = size + "px";
    if (below > size * 3.2) {
      // A tall bar under the picture: put the text there, clear of burned-in captions.
      line.style.bottom = Math.round(below - size * 2.9) + "px";
    } else {
      line.style.bottom = Math.round(below + ph * (isYouTube && !document.fullscreenElement ? 0.12 : 0.08)) + "px";
    }

    // Turned off (or nothing fetched yet for this video): only the ON/OFF button stays on screen.
    toggle.style.display = adPlaying() ? "none" : "flex";
    if (!isYouTube) rateBtn.style.display = adPlaying() ? "none" : "flex";
    paintControls(video);
    if (!enabled || key !== currentKey) {
      line.style.display = "none";
      if (!(badgeHideAt && performance.now() < badgeHideAt)) badge.style.display = "none";
      return;
    }

    const c = adPlaying() ? null : cueAt(video.currentTime);
    if (c && (c.ko || c.ja)) {
      setText(ko, c.ko || c.ja);
      setText(ja, mode === 1 && c.ko ? c.ja : "");
      ja.style.display = ja.textContent ? "block" : "none";
      line.style.display = "block";
    } else {
      line.style.display = "none";
    }

    // Status badge: shown while subtitles are not ready at the current position, only until
    // subtitles have appeared for this video. After that only errors are shown.
    if (c && (c.ko || c.ja)) shownSubs = true;
    const now = performance.now();
    if (badgeHideAt && now < badgeHideAt) return;
    if (status.status === "error") {
      badgeText((status.message || "오류") + " (탭하면 다시 시도)");
    } else if (status.status === "offline") {
      badgeText("자막 서버에 연결할 수 없음 (Termux에서 aria 실행)");
    } else if (!hasSubs(video.currentTime) && !shownSubs && status.status !== "done" && status.status !== "skipped") {
      const p = status.progress || {};
      let msg = status.message || "자막 준비 중…";
      if (p.working && p.audio_received != null) msg += ` (${Math.round(p.audio_received)}s)`;
      badgeText(msg);
    } else {
      badge.style.display = "none";
    }
  }

  // ------------------------------------------------------------------ polling
  let polling = false;
  let lastPoll = -Infinity;   // -Infinity: ask at the next tick, whatever the interval
  let waitSince = 0;          // when the viewer came to this place in the video
  let seekingAt = 0;
  function askNow() { lastPoll = -Infinity; waitSince = performance.now(); }

  let videoSeenAt = 0;
  let previousSrc = "";       // source of the video that was playing before this one

  async function poll() {
    const video = findVideo();
    const key = video && videoKey(video);
    if (!key || adPlaying()) return;
    if (key !== currentKey) {
      const firstPage = currentKey === null;
      currentKey = key; cues = []; cueWindow = null; status = { status: "idle" }; shownSubs = false;
      videoSeenAt = waitSince = performance.now();
      previousSrc = playingSrc;
      wrongMedia.clear();
      // A new video in a single-page site: forget the previous video's streams (loaded before
      // the address changed, or well before this source when that came first). The first page
      // keeps everything loaded since the page opened.
      if (!firstPage) mediaSince = srcOf(video) === playingSrc ? playingSince - 10000 : urlChangedAt - 2000;
    }
    if (srcOf(video) !== playingSrc) { playingSrc = srcOf(video); playingSince = performance.now(); }
    const media = mediaUrl(video);
    // Off YouTube, give the player a few seconds to request its playlist, so the server
    // doesn't first try a preview clip, or download the page with yt-dlp.
    const sure = media && (media === srcOf(video) || HLS_RE.test(media));
    if (!isYouTube && !sure && performance.now() - videoSeenAt < 5000) return;
    const playing = !video.paused && document.visibilityState === "visible";
    // YouTube changes its address first: the position is still one in the previous video.
    const notYet = isYouTube && previousSrc && srcOf(video) === previousSrc && performance.now() - videoSeenAt < 3000;
    const t = notYet ? 0 : video.currentTime || 0;
    const q = new URLSearchParams({ url: key, t: t.toFixed(2), playing: playing ? "1" : "0", win: "1" });
    if (media) q.set("media", media);
    if (media && isFinite(video.duration)) q.set("dur", video.duration.toFixed(1));
    // Phones/tablets are served even in "desktop site" mode (desktop User-Agent).
    if (navigator.maxTouchPoints > 0 || "ontouchstart" in window) q.set("touch", "1");
    if (TOKEN) q.set("k", TOKEN);
    if (retryNext) { q.set("retry", "1"); retryNext = false; }
    try {
      const d = await api(q.toString());
      if (key !== currentKey) return;
      if (d.error === "forbidden") { status = { status: "error", message: d.message }; return; }
      if (d.error) { status = { status: "error", message: d.error }; return; }
      if (d.wrong_media && !wrongMedia.has(d.wrong_media)) {
        wrongMedia.add(d.wrong_media);
        if (mediaUrl(video)) { askNow(); return; }    // offer the next stream at once
      }
      if (d.status === "skipped" && status.status !== "skipped")
        badgeText("일본어 영상이 아님 (그래도 만들려면 자막 버튼을 껐다 켜기)", 4000);
      status = d;
      cues = (d.cues || []).slice().sort((a, b) => a.s - b.s);
      cueWindow = d.window || null;
    } catch (e) {
      status = { status: "offline" };
    }
  }

  async function tick() {
    const address = pageAddress();     // also while there is no video: notes when it changed
    if (polling || !enabled) return;   // off: no requests, so no quota is used
    const video = findVideo();
    const now = performance.now();
    if (video && video.seeking && now - seekingAt < 300) return;   // dragged along the seek bar: wait until it stays
    const active = video && !video.paused && document.visibilityState === "visible";
    // Every tick while subtitles are being made for the viewer's place, so they show at once;
    // otherwise 1 s while playing (the server follows the viewer's position), 5 s when not.
    const waiting = video && now - waitSince < 20000 && !hasSubs(video.currentTime)
      && ["idle", "queued", "downloading", "processing"].includes(status.status);
    const interval = waiting ? 0 : status.status === "disabled" || status.status === "skipped" ? 60000
      : status.status === "offline" ? 4000 : (active ? 1000 : 5000);
    const done = status.status === "done" && cueWindow && video &&
      video.currentTime > cueWindow[0] + 5 && video.currentTime < cueWindow[1] - 60;
    const newVideo = (video ? videoKey(video) : address) !== currentKey;   // moved to another video: don't wait
    if (!newVideo && now - lastPoll < (done ? 10000 : interval)) return;
    lastPoll = now;
    polling = true;
    try { await poll(); } finally { polling = false; }
  }

  // Seeking should be answered immediately, not on the next interval.
  document.addEventListener("seeking", () => { seekingAt = waitSince = performance.now(); }, true);
  document.addEventListener("seeked", askNow, true);
  document.addEventListener("play", askNow, true);

  setInterval(tick, 250);
  (function loop() { try { render(); } catch (e) { /* keep running */ } requestAnimationFrame(loop); })();
})();
