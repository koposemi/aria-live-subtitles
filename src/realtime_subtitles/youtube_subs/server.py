"""
ARIA YouTube subtitle server.

Runs on http://127.0.0.1:8765. The browser userscript sends the video id and
the current playback time; the server reads the video's audio with ffmpeg (links to
YouTube audio come from yt-dlp), then recognises (Groq Whisper) and translates (Groq
LLM) it in 30 s windows, starting at the viewer's position and working ahead of playback.
Finished subtitles are cached in <project>/cache/youtube/<id>.json.

Run with:  python -m realtime_subtitles.youtube_subs.server
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import numpy as np

from ..logger import info, warning, error
from . import groq_client
from .groq_client import GroqBusy, GroqUnavailable
from .hooks import SUBS_HOOKS, ROUTES, CLEANUP_HOOKS, SOUND_WORDS, LOW_VARIANTS  # shared with plugins
from .youtube_links import FFMPEG_PIECES, FORMAT, FORMAT_SORT, LinkError, YouTubeLinks

# Wi-Fi mode (ARIA_LAN=1): listen on the local network so other devices on the same
# Wi-Fi can connect. Requests from other devices must carry the access token (?k=...).
# Off by default: only this device's own browser (127.0.0.1) can reach the server.
LAN_MODE = os.environ.get("ARIA_LAN", "0") == "1"
HOST = "0.0.0.0" if LAN_MODE else "127.0.0.1"
PORT = int(os.environ.get("ARIA_PORT", "8765"))
# Downloaded audio is kept on disk and only the window being recognised is decoded
# (decoded whole instead when seeking in the file is not sample-exact).
FILE_IDLE_DELETE_SEC = 30 * 60   # delete a kept audio file unused this long
TOKEN_FILE = Path.home() / ".config" / "realtime-subtitles" / "mobile_token.txt"
CUE_WINDOW_BEHIND = 30.0    # with ?win=1 only cues near the viewer are sent
CUE_WINDOW_AHEAD = 300.0
# Subtitles only for phones/tablets: desktop browsers get "disabled" and cost no recognition
# or translation quota. ARIA_ALLOW_DESKTOP=1 serves them too.
ALLOW_DESKTOP = os.environ.get("ARIA_ALLOW_DESKTOP") == "1"
MOBILE_UA_RE = re.compile(r"Android|iPhone|iPad|iPod|Mobile", re.I)
SAMPLE_RATE = 16000
BLOCK_SEC = 10 * 60
STREAM_READ_TIMEOUT_SEC = 40
STREAM_SEEK_GAP_SEC = 30
STREAM_TAIL_SEC = 2        # sound this much shorter than its video is complete
LINK_TRIES = 3             # YouTube links that fail in a row before the file is downloaded instead
CUE_TIMING_VERSION = 1
WINDOW_SEC = 30.0          # audio recognised per step
FIRST_WINDOW_SEC = 12.0    # the step the viewer is waiting for
LOOKBEHIND_SEC = 2.0       # start a little before the viewer's position
MAX_SENTENCE_CHARS = 40    # merge Whisper pieces into sentences up to this length
MERGE_GAP_SEC = 0.6        # pieces closer than this may belong to one sentence
RETRY_AHEAD_SEC = 45.0     # retry lines left in Japanese once this much is ready ahead
JA_RETRY_BATCH = 20        # lines left in Japanese (Groq failed) translated again per try
JA_RETRY_SEC = 60.0        # wait between tries while Groq keeps failing
JA_TRIES = 3               # a line the models answered without translating stays Japanese after this

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CACHE_DIR = Path(os.environ["ARIA_CACHE_DIR"]) if os.environ.get("ARIA_CACHE_DIR") \
    else PROJECT_ROOT / "cache" / "youtube"
TMP_DIR = CACHE_DIR / "tmp"

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_ORIGINS = ("https://www.youtube.com", "https://m.youtube.com")
USERSCRIPT_PATH = PROJECT_ROOT / "youtube" / "aria-youtube.user.js"
# ARIA_EXTRA_MATCH="https://site.example/* https://other.example/*": extra sites the served
# userscript runs on (added as @match lines), without editing the script file.
EXTRA_MATCH = os.environ.get("ARIA_EXTRA_MATCH", "").split()


def resolve_source(page_url: str) -> Optional[tuple]:
    """Map a page URL to (job key, URL for yt-dlp). YouTube links use the video id as key."""
    try:
        u = urlparse(page_url)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.netloc:
        return None
    host = u.netloc.lower().split(":")[0]
    if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com") or host == "youtu.be":
        vid = None
        if host == "youtu.be":
            vid = u.path.strip("/").split("/")[0]
        elif u.path == "/watch":
            vid = (parse_qs(u.query).get("v") or [""])[0]
        else:
            m = re.match(r"^/(?:embed|shorts|live|v)/([A-Za-z0-9_-]{11})", u.path)
            vid = m.group(1) if m else None
        if vid and VIDEO_ID_RE.match(vid):
            return vid, f"https://www.youtube.com/watch?v={vid}"
        return None
    clean = u._replace(fragment="").geturl()
    return "u_" + hashlib.sha1(clean.encode("utf-8")).hexdigest()[:20], clean


# ffmpeg's default User-Agent ("Lavf/...") is refused by many video CDNs.
BROWSER_UA = "Mozilla/5.0 (Android 14; Mobile; rv:132.0) Gecko/132.0 Firefox/132.0"


_public_hosts: dict = {}   # (host, port) -> when it was last found public


def public_media_url(media: str) -> str:
    """Accept a player-observed media URL (HLS playlist or media file) on a public host.

    The phone script sends the stream its page is playing. Only http(s) URLs whose host
    resolves exclusively to public internet addresses are fetched, so the server cannot
    be pointed at this device or others on the local network.
    """
    if not media or len(media) > 4096:
        return ""
    try:
        u = urlparse(media)
        port = u.port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname:
        return ""
    host = (u.hostname, port or (443 if u.scheme == "https" else 80))
    if time.monotonic() - _public_hosts.get(host, -math.inf) < 60:
        return media                    # asked with every poll: no lookup each time
    try:
        infos = socket.getaddrinfo(*host, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return ""
    for info_ in infos:
        try:
            if not ipaddress.ip_address(info_[4][0].split("%")[0]).is_global:
                return ""
        except ValueError:
            return ""
    if not infos:
        return ""
    _public_hosts[host] = time.monotonic()
    return media


def page_referer(page: str) -> str:
    """The Referer a player on this page sends: the page origin."""
    try:
        u = urlparse(page)
    except ValueError:
        return ""
    return f"{u.scheme}://{u.netloc}/" if u.scheme in ("http", "https") and u.netloc else ""


# Japanese sentence endings: punctuation or common final forms.
SENTENCE_END_RE = re.compile(r"(?:[。．！？!?]|です|ます|ました|でした|ません|ください|たい|ない|よね|ね|よ|か|な|だ|た)$")
# Interjections and breathing ("ああ", "うん…", "はぁはぁ"): no subtitle, so nothing is sent for
# translation. Only lines made entirely of these sounds; "ああ、そうです" is translated.
FILLER_CHARS_RE = re.compile(
    r"^[あいうえおぁぃぅぇぉんっゃゅょはひふへほアイウエオァィゥェォンッャュョハヒフヘホ"
    r"ー〜～\s、。．,.!！?？…・♡♥]+$")
# Short words written only with those sounds that do carry meaning ("yes", "good", "no", "hey",
# "a lie"). Back-channel sounds such as うん/ええ/へえ get no subtitle and no translation request.
FILLER_KEEP = {"はい", "いい", "いえ", "おい", "うそ"}
# Short words that still mean something when cut off with っ ("いやっ" = "no!").
SHORT_KEEP = FILLER_KEEP | {"いや", "やだ", "だめ", "ダメ", "ヤダ", "イヤ", "もう", "ほら", "どう", "やめ", "まって"}


def is_filler(text: str) -> bool:
    """True for lines that get no subtitle and no translation request: interjections,
    back-channel sounds (うん), shouts (あ゛ー), SOUND_WORDS and stray English fragments ("me")."""
    raw = re.sub(r"[\s、。．,.!！?？…・♡♥ー〜～]", "", text)
    core = re.sub(r"[っッ]", "", raw)
    if not core:
        return True
    if core in FILLER_KEEP:
        return False
    if FILLER_CHARS_RE.match(text):
        return True
    plain = raw.rstrip("っッ")
    if raw in SOUND_WORDS or plain in SOUND_WORDS:
        return True
    if ("゛" in raw or "゜" in raw) and len(raw) <= 6:      # "あ゛ー": a voiced vowel is a shout, not a word
        return True
    if raw[-1] in "っッ" and len(raw) <= 3 and plain not in SHORT_KEEP:   # cut-off sound: "んっ", "ドッ"
        return True
    if re.fullmatch(r"[a-z]{1,3}", raw):                    # Whisper slipping into English: "me", "oh"
        return True
    return False


PUNCT_END = "。！？!?…"
LONG_END_RE = re.compile(r"(?:です|ます|ました|でした|ません|ください|ですか|ますか)$")
PUNCT_SOFT = "、,，"


def words_to_lines(words: list, offset: float) -> list:
    """Word timestamps -> short subtitle lines [(start, end, text)] (about 6-20 characters each).

    Used instead of Groq's segment times, which in about a third of windows are placeholder
    values on a 2-second grid; word times are real. Lines end at sentence ends and pauses; an
    over-long line is cut after its last comma rather than inside a word, and a 1-2 character
    leftover ("ま。" of a drawn-out "ただ…いま") is joined to its neighbour."""
    lines, cur = [], []                      # cur: [(start, end, text), ...] of the open line

    def flush(ws):
        if ws:
            lines.append([ws[0][0], ws[-1][1], "".join(w[2] for w in ws)])

    for ws, we, w in words:
        w = w.strip()
        if not w or (len(w) >= 3 and is_filler(w)):   # no subtitle (1-2 char words are particles: keep)
            continue
        a, b = offset + ws, offset + we
        if cur:
            gap = a - cur[-1][1]
            n = sum(len(x[2]) for x in cur)
            ended = SENTENCE_END_RE.search("".join(x[2] for x in cur))
            if gap > 0.45 or (n >= 10 and gap > 0.12) or (ended and n >= 5 and gap > 0.2):
                flush(cur)
                cur = []
            elif n + len(w) > 20:
                cut = max((i for i, x in enumerate(cur) if x[2][-1] in PUNCT_SOFT + PUNCT_END), default=None)
                if cut is not None and cut < len(cur) - 1:
                    flush(cur[:cut + 1])
                    cur = cur[cut + 1:]
                else:
                    flush(cur)
                    cur = []
        cur.append((a, b, w))
        text = "".join(x[2] for x in cur)
        # Immediate line end only on punctuation or an unmistakable ending (です/ます/...); a
        # one-character ending (だ, た, な ...) may be inside a word ("ただいま"), so it only ends
        # the line when a pause follows (checked above).
        if (text[-1] in PUNCT_END or (text[-1] in PUNCT_SOFT and len(text) >= 8)
                or (len(text) >= 7 and LONG_END_RE.search(text))):
            flush(cur)
            cur = []
    flush(cur)
    merged = []
    for ln in lines:
        core = re.sub(r"[、。．,.!！?？…\s「」『』()（）]", "", ln[2])
        if not core:                                   # punctuation only
            continue
        if (merged and len(core) <= 2 and ln[0] - merged[-1][1] < 2.5 and len(merged[-1][2]) < 24
                and merged[-1][2][-1] not in PUNCT_END):
            merged[-1][1], merged[-1][2] = ln[1], merged[-1][2] + ln[2]
        else:
            merged.append(ln)
    return [tuple(x) for x in merged]


# --------------------------------------------------------------------------- speech detection

def speech_regions(audio: np.ndarray, min_silence_ms: int = 500, pad_ms: int = 80) -> list:
    """[{"start": sample, "end": sample}, ...] of speech in 16 kHz float audio.

    From loudness alone: frames louder than a threshold relative to the loudest parts,
    joined across short gaps."""
    frame = SAMPLE_RATE * 30 // 1000
    n = len(audio) // frame
    if n == 0:
        return []
    rms = np.sqrt((audio[: n * frame].reshape(n, frame).astype(np.float64) ** 2).mean(axis=1))
    thr = max(0.003, 0.08 * float(np.percentile(rms, 95)))
    loud = rms > thr
    regions, start = [], None
    gap_frames = max(1, min_silence_ms // 30)
    quiet = 0
    for i, flag in enumerate(loud):
        if flag:
            if start is None:
                start = i
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet >= gap_frames:
                regions.append((start, i - quiet + 1))
                start, quiet = None, 0
    if start is not None:
        regions.append((start, n - quiet))
    pad = SAMPLE_RATE * pad_ms // 1000
    return [{"start": max(0, a * frame - pad), "end": min(len(audio), b * frame + pad)}
            for a, b in regions if (b - a) * 30 >= 120]


# --------------------------------------------------------------------------- models

class Engines:
    """Groq recognition + translation, shared by all jobs."""

    def __init__(self) -> None:
        self.groq = groq_client.GroqPool()
        self.cloud = self.groq.available
        self.last_asr = self.last_mt = "-"

    def load(self) -> None:
        if not self.cloud:
            raise RuntimeError("Groq API 키가 없습니다 (~/.config/realtime-subtitles/groq_key.txt)")

    def transcribe(self, audio: np.ndarray):
        # No speech (music, silence): send nothing. Saves quota and avoids Whisper
        # inventing text over silence.
        if not speech_regions(audio, min_silence_ms=500):
            self.last_asr = "groq"
            return []
        try:
            segments = self.groq.transcribe(audio, words=True)
        except GroqBusy as e:
            raise CloudUnavailable(str(e)) from e
        except GroqUnavailable as e:       # the same request would be refused again: stop asking
            warning(f"YouTubeSubs: recognition refused: {e}")
            raise RuntimeError("Groq가 음성 인식 요청을 거부했습니다") from e
        self.last_asr = "groq"
        return segments

    def translate_lines(self, lines: list, context: list) -> tuple:
        """Translate a window's subtitle lines. Returns (korean lines, tag per line).

        Groq translates them together with earlier lines as context ("llm"). Other lines keep
        their Japanese text for now: "ja" when Groq can't answer (limit, network), "none" when
        it answered without a translation for the line.
        """
        out, failed = [None] * len(lines), "none"
        if lines:
            try:
                out = self.groq.translate(lines, context)
            except GroqUnavailable as e:
                failed = "ja" if isinstance(e, GroqBusy) else "none"
                warning(f"YouTubeSubs: Groq translation unavailable ({e}); keeping Japanese for now")
        tags = ["llm" if t else failed for t in out]
        out = [t or ja for t, ja in zip(out, lines)]
        self.last_mt = "groq:" + (self.groq.last_model.split("/")[-1] or "?")
        return out, tags


# --------------------------------------------------------------------------- jobs

def merge_ranges(ranges: list) -> list:
    merged: list = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


@dataclass(eq=False)
class Job:
    video_id: str                   # job key: YouTube id or "u_<hash>" for other sites
    status: str = "queued"          # queued | downloading | processing | ready | done | error | skipped
    source_url: str = ""            # page URL given to yt-dlp
    message: str = ""
    duration: float = 0.0
    stream_input: str = ""
    viewer_off: bool = False        # the viewer turned subtitles off: no new work until polled
    any_language: bool = False      # the viewer wants subtitles though the video is not Japanese
    media_mode: bool = False        # source_url is a stream the phone's player is playing
    referer: str = ""               # Referer header for that stream (the page origin)
    player_duration: float = 0.0    # length the player shows for the video (0 = not known)
    wrong_media: str = ""           # stream URL found to be another clip; the script sends the next one
    link_agent: str = ""            # User-Agent that goes with a YouTube link in stream_input
    link_failures: int = 0          # YouTube links that failed in a row
    use_file: bool = False          # no YouTube link works: download the file with the yt-dlp command
    audio: Optional[np.ndarray] = None
    audio_path: Optional[Path] = None   # window decode mode: downloaded file kept on disk
    seek_shift: Optional[int] = None    # samples a seeked decode is late vs. a decode from 0
    stream_audio: Optional[StreamAudioBuffer] = field(default=None, repr=False)
    seek_audio: Optional[StreamAudioBuffer] = field(default=None, repr=False)
    window_audio: Optional[StreamAudioBuffer] = field(default=None, repr=False)
    cues: list = field(default_factory=list)       # [{"s","e","ja","ko"}], sorted by s
    covered: list = field(default_factory=list)    # merged [[a, b], ...] processed ranges
    busy: list = field(default_factory=list)       # [[a, b], ...] being processed right now
    want_pos: float = 0.0
    playing: bool = True            # viewer's video is playing in a visible tab
    playback_anchor: Optional[float] = None
    stream_retry_at: float = 0.0
    restart_stream: bool = False
    ja_retry_at: float = 0.0        # monotonic time to retry lines left in Japanese
    work_range: Optional[tuple[float, float]] = None
    work_started_at: float = 0.0
    last_poll: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)
    audio_lock: threading.Lock = field(default_factory=threading.Lock)    # opening/reading stream audio

    # ---- coverage helpers
    def add_covered(self, a: float, b: float) -> None:
        self.covered = merge_ranges(self.covered + [[a, b]])

    def ahead(self) -> float:
        """Seconds of finished subtitles ahead of the viewer."""
        for a, b in self.covered:
            if a <= self.want_pos + 0.01 < b:
                return b - self.want_pos
        return 0.0

    def update_playback(self, position: float, now: float) -> None:
        elapsed = now - self.last_poll
        movement = position - self.want_pos
        if (self.playback_anchor is None or elapsed > 60
                or movement < -2 or movement > 5 + 2 * elapsed):
            self.playback_anchor = max(0.0, position - LOOKBEHIND_SEC)
            self.stream_retry_at = 0.0
        self.want_pos = position
        self.last_poll = now

    def block_bounds(self) -> tuple[float, float, float]:
        position = min(self.want_pos, max(0.0, self.duration - 0.001))
        start = int(position // BLOCK_SEC) * BLOCK_SEC
        return start, min(start + BLOCK_SEC, self.duration), min(start + 2 * BLOCK_SEC, self.duration)

    def next_start(self) -> Optional[float]:
        """Where to recognise next: one ten-minute block of spare ahead of the viewer.

        1. from the viewer to the end of the current ten-minute block,
        2. then the whole next block (the spare),
        3. then holes a forward seek left between finished parts of these blocks.
        When the viewer moves into the spare block, the block after it becomes the spare.
        The start of the block before the viewer's first position is not processed unless
        they go back to it, so no quota is spent on it.
        """
        if self.duration <= 0:
            return None
        pos = max(0.0, min(self.want_pos - LOOKBEHIND_SEC, self.duration))
        block_start, block_end, next_end = self.block_bounds()
        anchor = pos if self.playback_anchor is None else max(block_start, self.playback_anchor)
        ranges = merge_ranges(self.covered + self.busy)
        for candidate, limit in ((anchor, block_end), (block_end, next_end)):
            for a, b in ranges:
                if a <= candidate < b:
                    candidate = b
            if candidate < limit - 0.05:
                return candidate
        # Seeking forward past the finished part leaves a hole behind; seeking back a little
        # then lands in it. Fill holes between finished parts once the spare is ready.
        for (_a, b), (a2, _b2) in zip(ranges, ranges[1:]):
            if b < next_end and a2 > block_start and a2 - b > 0.05:
                return max(b, block_start)
        return None

    def progress(self) -> dict:
        start, end, next_end = self.block_bounds()
        blocks = []
        for a, b in ((start, end), (end, next_end)):
            if b > a:
                complete = sum(max(0, min(y, b) - max(x, a)) for x, y in self.covered)
                blocks.append({"start": a, "end": b, "completed": round(complete, 2)})
        return {"blocks": blocks, "working": self.work_range,
                "retry_in": math.ceil(max(0, self.stream_retry_at - time.monotonic()))}

    def to_json(self) -> dict:
        with self.lock:
            return {
                "video_id": self.video_id,
                "status": self.status,
                "message": self.message,
                "duration": round(self.duration, 2),
                "covered": [[round(a, 2), round(b, 2)] for a, b in self.covered],
                "cues": list(self.cues),
                "progress": self.progress(),
            }


def too_short(duration: float, player_duration: float) -> bool:
    """True when a stream can't be what the player shows, e.g. a preview clip from elsewhere on
    the page. A longer stream is fine: the player may be showing an ad before the video."""
    return player_duration > 0 and duration + 10 < 0.9 * player_duration


class StreamReadError(RuntimeError):
    """A stream interruption that can be retried from the current subtitle position."""


class CloudUnavailable(RuntimeError):
    """Groq can't answer now (limits, internet): retry later."""


class StreamAccessError(RuntimeError):
    """The origin refused access to stream audio."""


class StreamAudioPending(Exception):
    """The sequential download is healthy but has not reached this window yet."""


class StreamAudioBuffer:
    """Retain a sequential PCM download on disk for subtitle windows and seeks."""

    def __init__(self, command: list[str], source: str, start: int, end: int) -> None:
        self.source = source
        self.start = start
        self.end = end
        self.audio = tempfile.TemporaryFile(mode="w+b", dir=TMP_DIR, buffering=0)
        self.size = 0
        self.changed = threading.Condition()
        self.denied_at: Optional[int] = None
        self.interrupted = False
        self.missing = 0            # runs in a row that got nothing but a segment that can't be had
        try:
            self._start(command)
        except BaseException:
            self.audio.close()
            raise

    def _start(self, command: list[str]) -> None:
        self.started_at = self.size
        self.broken = self.skipping = self.nothing_more = False
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        bufsize=0)
        self.finished = False
        self.last_progress = time.monotonic()
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.diagnostics = threading.Thread(target=self._read_diagnostics, daemon=True)
        self.diagnostics.start()
        self.reader.start()

    def _read_diagnostics(self) -> None:
        with self.process.stderr as pipe:
            for line in pipe:
                if re.search(rb"\b(?:401 Unauthorized|403 Forbidden)\b", line, re.I):
                    with self.changed:
                        if self.denied_at is None:
                            self.denied_at = self.size & ~1
                        self.changed.notify_all()
                    if self.process.poll() is None:
                        self.process.kill()
                    break
                if re.search(rb"HTTP error|I/O error|Input/output error|Connection|timed out", line, re.I):
                    self.broken = True
                if b"failed too many times, skipping" in line:
                    # ffmpeg goes on with the next segment: everything after it would come too early.
                    self.broken = self.skipping = True
                    if self.process.poll() is None:
                        self.process.kill()
                    break

    def _receive(self) -> None:
        try:
            with self.process.stdout as pipe:
                while block := pipe.read(64 * 1024):
                    with self.changed:
                        if self.denied_at is not None:
                            break
                        self.audio.seek(self.size)
                        self.size += self.audio.write(block)
                        self.last_progress = time.monotonic()
                        self.changed.notify_all()
        finally:
            self.process.wait()
            self.diagnostics.join()
            with self.changed:
                gained = self.size > self.started_at
                self.nothing_more = self.process.returncode == 0 and not self.broken and not gained
                self.missing = self.missing + 1 if self.skipping and not gained else 0
                self.finished = True
                self.changed.notify_all()

    def read(self, start: int, end: int, allow_short_tail: bool) -> bytes:
        first, last = (start - self.start) * 2, (end - self.start) * 2
        with self.changed:
            self.changed.wait_for(lambda: self.size >= last or self.finished or self.denied_at is not None,
                                  timeout=0.25)     # short: the viewer may jump meanwhile
            if self.denied_at is not None and last > self.denied_at:
                raise StreamAccessError("영상 서버가 오디오 접근을 거부했습니다 (401/403).")
            available = self.size & ~1
            if available < last:
                if not self.finished:
                    if time.monotonic() - self.last_progress >= STREAM_READ_TIMEOUT_SEC:
                        raise TimeoutError("스트림에서 40초 동안 새 오디오를 받지 못했습니다")
                    raise StreamAudioPending()
                # Sound often ends a little before its video. When more is missing, it is read
                # again once; if nothing more comes, the rest of the video has no sound.
                short_tail = allow_short_tail and last - available <= STREAM_TAIL_SEC * SAMPLE_RATE * 2
                if not (short_tail or self.nothing_more):
                    raise RuntimeError("현재 구간 오디오를 끝까지 읽지 못했습니다")
            self.audio.seek(first)
            return self.audio.read(max(0, min(last, available) - first))

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.reader.join()

    def add_silence(self, seconds: int) -> None:
        with self.changed:
            self.size &= ~1
            self.audio.seek(self.size)
            self.size += self.audio.write(bytes(seconds * SAMPLE_RATE * 2))

    def restart(self, command: list[str]) -> None:
        self.stop()
        with self.changed:
            self.size &= ~1
            self.denied_at = None
            self.interrupted = False
        self._start(command)

    def close(self) -> None:
        self.stop()
        with self.changed:
            self.audio.close()

    def received_through(self) -> float:
        with self.changed:
            usable = self.size if self.denied_at is None else self.denied_at
            return (self.start + usable // 2) / SAMPLE_RATE


class JobManager:
    def __init__(self, engines: Engines) -> None:
        self.engines = engines
        self.links = YouTubeLinks(CACHE_DIR / "youtube_visitor.txt")
        self.use_links = False          # set once the worker has checked that they can be used here
        self.jobs: dict[str, Job] = {}
        self.running: list = []         # jobs being worked on now (see _worker)
        self.lock = threading.Lock()
        self.save_lock = threading.Lock()
        self.wake = threading.Event()
        self.ready = threading.Event()
        self.load_error: Optional[str] = None
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._worker, daemon=True, name="YouTubeSubs_Worker").start()

    # ---- API
    def stop(self, video_id: str) -> bool:
        """Viewer turned subtitles off: the worker skips this job until it is polled again.

        The window being recognised right now still finishes; nothing further is started.
        """
        with self.lock:
            job = self.jobs.get(video_id)
            if job is None:
                return False
            with job.lock:
                # A flag, not an old last_poll: idle cleanup must not delete the kept
                # audio, so turning subtitles back on continues without a new download.
                job.viewer_off = True
                job.playing = False
        info(f"YouTubeSubs: {video_id} stopped by viewer (subtitles off)")
        return True

    def poll(self, video_id: str, t: float, source_url: str = "", media: str = "",
             playing: bool = True, retry: bool = False,
             referer: str = "", player_duration: float = 0.0) -> dict:
        with self.lock:
            job = self.jobs.get(video_id)
            if job is None:
                job = self._load_cached(video_id) or Job(video_id)
                self.jobs[video_id] = job
            if (media and media != job.source_url and job.duration > 0
                    and too_short(job.duration, player_duration)):
                # This job was made from another, shorter clip: start over with the right stream.
                info(f"YouTubeSubs: {video_id} restarted: made from a {job.duration:.0f}s clip")
                old = [b for b in (job.stream_audio, job.seek_audio) if b is not None]
                threading.Thread(target=lambda: [b.close() for b in old], daemon=True).start()
                job = self.jobs[video_id] = Job(video_id)
            with job.lock:
                job.player_duration = player_duration
                # The stream the phone is playing beats asking yt-dlp about the page: it
                # works on sites yt-dlp doesn't know. A new stream URL (players refresh
                # signed URLs) is taken while the job is waiting or has failed.
                if media and job.status in ("queued", "error") and media != job.source_url:
                    job.source_url = media
                    job.media_mode = True
                    job.wrong_media = ""
                    job.referer = referer
                    job.stream_input = ""
                    job.status = "queued"
                    job.message = ""
                elif source_url and not job.source_url:
                    job.source_url = source_url
                if retry and job.status in ("error", "skipped"):
                    job.any_language = job.any_language or job.status == "skipped"
                    job.status = "queued"
                    job.message = ""
                    job.stream_retry_at = 0.0
                    job.restart_stream = True
                    job.link_failures, job.use_file = 0, False
                job.viewer_off = False   # any poll means subtitles are on again
                anchor = job.playback_anchor
                job.update_playback(max(0.0, t), time.time())
                job.playing = playing
                if job.status == "ready" and job.next_start() is not None:
                    job.status = "queued"
                arrived = (job.playback_anchor != anchor and job.status in ("queued", "processing")
                           and (job.duration <= 0 or job.next_start() is not None))
        self.wake.set()
        if arrived:                      # opened or jumped: sound to recognise comes any moment
            self.engines.groq.connect_ahead()
        data = job.to_json()
        if job.wrong_media:
            data["wrong_media"] = job.wrong_media
        buffer = job.stream_audio
        working = data["progress"]["working"]
        if buffer is not None and buffer.source == job.stream_input:
            downloaded = buffer.received_through()
            data["progress"]["downloaded_through"] = round(downloaded, 1)
            if data["message"] == "전체 스트림 오디오 받는 중…":
                minute, second = divmod(int(downloaded), 60)
                pct = min(100, int(100 * downloaded / data["duration"])) if data["duration"] else 0
                data["message"] += f" {minute}:{second:02d} 확보 ({pct}%)"
        window_audio = job.window_audio
        if (data["status"] == "processing" and working and window_audio is not None
                and window_audio.source == job.stream_input
                and window_audio.start / SAMPLE_RATE <= working[0] + 0.01):
            data["progress"]["audio_received"] = round(
                max(0.0, min(working[1], window_audio.received_through()) - working[0]), 1)
        if not self.ready.is_set() and job.status not in ("done", "error", "skipped"):
            data["message"] = self.load_error or "준비 중..."
            if self.load_error:
                data["status"] = "error"
        return data

    # ---- cache
    def _cache_path(self, video_id: str) -> Path:
        return CACHE_DIR / f"{video_id}.json"

    def _load_cached(self, video_id: str) -> Optional[Job]:
        p = self._cache_path(video_id)
        if not p.exists():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            os.utime(p)     # watched again: SUBS_KEEP_DAYS counts from the last use
            if d.get("cue_timing_version") != CUE_TIMING_VERSION:
                return None
            job = Job(video_id, status=d.get("status", "done"), duration=d.get("duration", 0.0),
                      cues=d.get("cues", []), covered=d.get("covered", []))
            # "ja" = translation failed and the Japanese line was kept: translate it again.
            if job.status != "done" or any(c.get("q") == "ja" for c in job.cues):
                job.status = "queued"  # resume: audio is downloaded again, covered parts skipped
            info(f"YouTubeSubs: loaded cache for {video_id} ({len(job.cues)} cues, {job.status})")
            return job
        except Exception as e:
            warning(f"YouTubeSubs: bad cache {p}: {e}")
            return None

    def _save(self, job: Job) -> None:
        if self.jobs.get(job.video_id) is not job:
            return                          # replaced while its last window was being made
        tmp = self._cache_path(job.video_id).with_suffix(".json.tmp")
        with self.save_lock:            # two windows may finish together: the later state must win
            d = job.to_json()
            d.pop("message", None)
            d.pop("progress", None)
            d["cue_timing_version"] = CUE_TIMING_VERSION
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._cache_path(job.video_id))

    # ---- worker
    def _pick_job(self) -> Optional[Job]:
        """The job that needs subtitles soonest.

        A video that is playing in a visible tab beats paused or background tabs, which
        keep polling but don't need subtitles right now. Among those, the one with the
        least subtitles ready ahead of the viewer goes first; ties go to the latest poll.
        """
        with self.lock:
            now = time.time()
            retry_clock = time.monotonic()
            active = [j for j in self.jobs.values()
                      if j.status in ("queued", "downloading", "processing")
                      and now - j.last_poll < 60 and j.stream_retry_at <= retry_clock
                      and not j.viewer_off]
            if not active:
                return None

            def priority(j: Job) -> tuple:
                ahead = j.ahead() if j.duration > 0 else 0.0
                return (0 if j.playing else 1, ahead, -j.last_poll)

            return min(active, key=priority)

    def _left_waiting(self, job: Job) -> bool:
        """True when nothing being made now is for the viewer's place in this video."""
        with job.lock:
            if job in self.running and not job.busy:
                return False                # it is being opened
            here = max(0.0, min(job.want_pos, job.duration - 0.1))
            return ((job.duration <= 0 or job.next_start() is not None)
                    and not any(a <= here + 0.01 < b for a, b in job.covered + job.busy))

    def _worker(self) -> None:
        """Hand out the work one piece at a time: open a video, or make one window.

        When the viewer jumps or opens another video, the window in progress is no longer what
        they wait for, but its request has been sent: it finishes on its own while a second
        piece starts at once for the new place. Never more than those two.
        """
        try:
            self.engines.load()
        except Exception as e:
            self.load_error = f"서버를 준비하지 못했습니다: {e}"
            error(f"YouTubeSubs: {self.load_error}")
            return
        self.use_links = self.links.prepare()
        self.ready.set()
        next_cleanup = 0.0
        while True:
            self.wake.clear()
            now = time.monotonic()
            if now >= next_cleanup:
                self._release_idle()
                next_cleanup = now + 10
            job = self._pick_job()
            if job is None or len(self.running) > 1 or (self.running and not self._left_waiting(job)):
                self.wake.wait(timeout=1.0)
                continue
            with self.lock:
                self.running.append(job)
            threading.Thread(target=self._work, args=(job,), daemon=True, name="YouTubeSubs_Work").start()

    def _work(self, job: Job) -> None:
        link = "" if job.media_mode else job.stream_input
        try:
            self._advance(job)
        except StreamAudioPending:
            pass
        except CloudUnavailable as e:
            warning(f"YouTubeSubs: {job.video_id}: {e}. Retrying in 30s.")
            with job.lock:
                job.stream_retry_at = time.monotonic() + 30
                job.work_range = None
                job.message = "Groq를 쓸 수 없음 (한도 또는 인터넷). 30초 후 다시 시도…"
        except StreamAccessError as e:
            warning(f"YouTubeSubs: {job.video_id}: stream audio access denied")
            if link:
                self._drop_link(job, link, refused=True)
                return
            with job.lock:
                job.status = "error"
                job.message = str(e)
        except StreamReadError as e:
            warning(f"YouTubeSubs: {job.video_id}: {e}")
            if link:
                self._drop_link(job, link, refused=False)
                return
            with job.lock:
                job.stream_retry_at = time.monotonic() + 10
                job.message = "스트림 연결이 지연되어 다시 시도하는 중…"
        except Exception as e:
            error(f"YouTubeSubs: {job.video_id}: {e}")
            with job.lock:
                job.status = "error"
                job.message = ("시간이 너무 오래 걸려 중단했습니다"
                               if isinstance(e, subprocess.TimeoutExpired) else str(e))
        finally:
            with self.lock:
                self.running.remove(job)
            self.wake.set()

    def _advance(self, job: Job) -> None:
        """Do one piece of work for a job."""
        if job.media_mode:
            if not job.stream_input:
                self._open_stream(job)
            self._step(job)
            return
        # Audio is needed only while there is unrecognised audio left.
        audio_needed = job.duration <= 0 or job.next_start() is not None
        if self.use_links and not job.use_file and VIDEO_ID_RE.match(job.video_id):
            if audio_needed and not job.stream_input:
                self._open_link(job)
            else:
                self._step(job)
            return
        has_audio = job.audio is not None or (
            job.audio_path is not None and job.audio_path.exists())
        if audio_needed and (job.duration <= 0 or not has_audio):
            self._download(job)
        else:
            self._step(job)

    def _release_idle(self) -> None:
        """Free decoded audio of videos nobody has watched for a while."""
        stale_streams = []
        stale_files = []
        now = time.time()
        with self.lock:
            for j in self.jobs.values():
                # A kept file costs disk, not memory: keep it longer so a viewer who comes
                # back (screen was off) needs no new download.
                if j.audio_path is not None and now - j.last_poll > FILE_IDLE_DELETE_SEC:
                    stale_files.append(j.audio_path)
                    j.audio_path = None
                    if j.status == "processing":
                        j.status = "queued"
                if now - j.last_poll <= 300:
                    continue
                if j.stream_audio is not None:
                    stale_streams.append(j.stream_audio)
                    j.stream_audio = None
                if j.seek_audio is not None:
                    stale_streams.append(j.seek_audio)
                    j.seek_audio = None
                j.window_audio = None
                if j.audio is not None:
                    j.audio = None
                    if j.status == "processing":
                        j.status = "queued"
        for buffer in stale_streams:
            buffer.close()
        for path in stale_files:
            path.unlink(missing_ok=True)

    @staticmethod
    def _download_error(output: str) -> str:
        """Turn yt-dlp output into a short Korean message for the overlay."""
        low = output.lower()
        if any(reason in low for reason in ("connectionreseterror", "10054", "connection reset")):
            return "영상 페이지에 연결하지 못했습니다. 브라우저의 스트림 주소를 확인합니다."
        if "unsupported url" in low:
            return "이 사이트는 지원되지 않습니다 (yt-dlp가 영상을 찾지 못함)"
        if "drm" in low:
            return "DRM으로 보호된 영상이라 자막을 만들 수 없습니다"
        if "is_live" in low or "live event" in low or "is live" in low:
            return "생방송은 지원하지 않습니다"
        if "sign in" in low or "login" in low or "cookies" in low or "private" in low:
            return "로그인이 필요한 영상이라 받을 수 없습니다"
        last = [l for l in output.strip().splitlines() if l.strip()]
        return "음성 다운로드 실패: " + (last[-1][:160] if last else "?")

    def _skip(self, job: Job) -> None:
        with job.lock:
            job.status = "skipped"
            job.message = "일본어 영상이 아님"
        info(f"YouTubeSubs: {job.video_id} is not in Japanese; skipped")

    def _open_link(self, job: Job) -> None:
        """Find the sound of a YouTube video, to be read from the viewer's position on."""
        with job.lock:
            job.status = "downloading"
            job.message = "음성 받는 중..."
        started = time.perf_counter()
        try:
            link = self.links.get(job.video_id, doubt=job.link_failures > 0)
        except LinkError as e:
            info(f"YouTubeSubs: {job.video_id} has no audio link ({str(e)[:150]})")
            job.use_file = True
            return
        if link.language and not link.language.startswith("ja") and not job.any_language:
            self._skip(job)
            return
        with job.lock:
            job.duration = job.duration or link.duration
            job.stream_input, job.link_agent = link.url, link.agent
            job.status = "processing"
            job.message = ""
        info(f"YouTubeSubs: {job.video_id} audio link in {time.perf_counter() - started:.1f}s, "
             f"{job.duration / 60:.1f} min")

    def _drop_link(self, job: Job, link: str, refused: bool) -> None:
        """Reading from a YouTube link failed: take a new one, after LINK_TRIES the whole file."""
        with job.lock:
            if job.stream_input != link:
                return                      # replaced already
            job.stream_input = ""
            job.link_failures += 1
            job.use_file = job.link_failures >= LINK_TRIES
            job.stream_retry_at = time.monotonic() + (0 if refused else 2)

    def _download(self, job: Job) -> None:
        """Download the whole audio file: pages other than YouTube, and YouTube without links."""
        with job.lock:
            job.status = "downloading"
            job.message = "음성 받는 중..."
        ytdlp = shutil.which("yt-dlp")
        ffmpeg = shutil.which("ffmpeg")
        if not ytdlp or not ffmpeg:
            raise RuntimeError("yt-dlp 또는 ffmpeg가 없습니다 (setup.sh를 다시 실행하세요)")
        for old in TMP_DIR.glob(f"{job.video_id}.*"):
            old.unlink(missing_ok=True)
        source = job.source_url or f"https://www.youtube.com/watch?v={job.video_id}"
        cmd = [ytdlp, "--no-playlist", "--no-progress", "--http-chunk-size", "10M",
               "-S", ",".join(FORMAT_SORT), "-f", FORMAT, "--match-filter", "!is_live",
               "-o", str(TMP_DIR / f"{job.video_id}.%(ext)s"),
               "--print", "after_move:filepath"]
        if not job.any_language:
            # Stops with exit code 101, before downloading, when the site says the video is in
            # another language; a video without that information passes.
            cmd += ["--break-match-filters", "language^=?ja"]
        if shutil.which("node"):
            cmd += ["--js-runtimes", "node"]
        cmd += ["--", source]
        t0 = time.perf_counter()
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        path = Path(lines[-1].strip()) if lines else None
        if r.returncode == 101 and not job.any_language:
            self._skip(job)
            return
        if r.returncode == 0 and path is None:      # filtered out by !is_live, without an error
            raise RuntimeError("생방송은 지원하지 않습니다")
        if r.returncode != 0 or not path or not path.exists():
            raise RuntimeError(self._download_error(r.stdout + "\n" + r.stderr))
        info(f"YouTubeSubs: {job.video_id} audio downloaded in {time.perf_counter() - t0:.1f}s")

        duration = self._file_duration(path)
        shift = self._calibrate_seek(path) if duration > 15 else None
        if shift is None:
            warning(f"YouTubeSubs: {job.video_id}: seeking is not sample-exact for this file; "
                    f"decoding it whole instead")
        else:
            with job.lock:
                job.seek_shift = shift
                job.audio_path = path
                job.audio = None
                job.duration = duration
                job.status = "processing"
                job.message = ""
            info(f"YouTubeSubs: {job.video_id} duration {duration / 60:.1f} min (window decode)")
            return

        dec = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(path),
                              "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
                             capture_output=True, timeout=600)
        path.unlink(missing_ok=True)  # keep nothing on disk but the subtitles
        if dec.returncode != 0 or not dec.stdout:
            raise RuntimeError("음성 디코딩 실패: " + dec.stderr.decode("utf-8", "replace")[-200:])
        audio = np.frombuffer(dec.stdout, dtype=np.int16)
        with job.lock:
            job.audio = audio
            job.duration = len(audio) / SAMPLE_RATE
            job.status = "processing"
            job.message = ""
        info(f"YouTubeSubs: {job.video_id} duration {job.duration / 60:.1f} min")

    @staticmethod
    def _file_duration(path: Path) -> float:
        probe = shutil.which("ffprobe")
        if not probe:
            raise RuntimeError("ffprobe를 찾을 수 없습니다")
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                           capture_output=True, text=True, timeout=60)
        try:
            duration = float(r.stdout.strip())
        except ValueError:
            duration = 0.0
        if not (0 < duration < float("inf")):
            raise RuntimeError("음성 파일 길이를 확인하지 못했습니다")
        return duration

    def _decode_pcm(self, path: Path, seek_sec: Optional[float], length_sec: float) -> np.ndarray:
        seek = ["-ss", f"{seek_sec:.3f}"] if seek_sec else []
        dec = subprocess.run(
            [self._ffmpeg_executable(), "-nostdin", "-loglevel", "error",
             *seek, "-i", str(path), "-t", f"{length_sec:.3f}",
             "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
            capture_output=True, timeout=120)
        if dec.returncode != 0:
            raise RuntimeError("음성 디코딩 실패: " + dec.stderr.decode("utf-8", "replace")[-200:])
        return np.frombuffer(dec.stdout[: len(dec.stdout) & ~1], dtype=np.int16)

    # A seeked ffmpeg decode can start a few samples off the timeline of a decode from the
    # file start (16 samples for YouTube opus). Whisper output changed with that 1 ms shift,
    # so each file is calibrated once and window audio is made sample-identical to the
    # whole-file decode; files where that cannot be shown are decoded whole instead.
    SEEK_PREROLL_SEC = 0.5

    def _calibrate_seek(self, path: Path) -> Optional[int]:
        try:
            ref = self._decode_pcm(path, None, 12.0)
            seek_ms = 4500
            win = self._decode_pcm(path, seek_ms / 1000, 6.0)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return None
        a, n = 5 * SAMPLE_RATE, 3 * SAMPLE_RATE
        target = ref[a:a + n]
        if len(target) < n or not target.any():
            return None
        base = a - seek_ms * SAMPLE_RATE // 1000
        for shift in sorted(range(-400, 401), key=abs):
            if 0 <= base + shift and np.array_equal(win[base + shift:base + shift + n], target):
                return shift
        return None

    def _decode_file_window(self, job: Job, start: float, end: float) -> np.ndarray:
        """Decode only [start, end) of the kept audio file, sample-identical to a whole decode."""
        path = job.audio_path
        if path is None or not path.exists():
            # The kept file was removed (idle cleanup): the worker downloads it again.
            with job.lock:
                job.audio_path = None
                job.status = "queued"
                job.work_range = None
            raise StreamAudioPending()
        a, b = int(start * SAMPLE_RATE), int(end * SAMPLE_RATE)
        seek_ms = max(0, math.floor((start - self.SEEK_PREROLL_SEC) * 1000))
        if seek_ms == 0:
            pcm = self._decode_pcm(path, None, end + 0.1)
            return pcm[a:b]
        pcm = self._decode_pcm(path, seek_ms / 1000, end - seek_ms / 1000 + 0.1)
        first = a - seek_ms * SAMPLE_RATE // 1000 + (job.seek_shift or 0)
        return pcm[first:first + (b - a)]

    @staticmethod
    def _is_hls(url: str) -> bool:
        return urlparse(url).path.lower().endswith(".m3u8")

    @classmethod
    def _media_input(cls, url: str, referer: str) -> list[str]:
        """ffmpeg input options for a stream the phone's player is playing."""
        opts = ["-rw_timeout", "8000000", "-user_agent", BROWSER_UA]
        if referer:
            opts += ["-referer", referer]
        if cls._is_hls(url):
            # Some CDNs disguise TS segments with other extensions.
            opts += ["-allowed_segment_extensions", "ALL", "-extension_picky", "0"]
        return opts + ["-i", url]

    @staticmethod
    def _master_variants(master_url: str, playlist: str) -> list[str]:
        base = urlparse(master_url)
        variants = []
        attributes = ""
        for line in playlist.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF:"):
                attributes = line.split(":", 1)[1]
            elif attributes and line and not line.startswith("#"):
                url = urljoin(master_url, line)
                target = urlparse(url)
                bandwidth = re.search(r"(?:^|,)BANDWIDTH=(\d+)(?:,|$)", attributes)
                audio_group = re.search(r'(?:^|,)AUDIO="[^"]+"', attributes)
                attributes = ""
                # A variant whose audio lives in a separate rendition (AUDIO group) has
                # no sound of its own; the master playlist (always a candidate) covers it.
                if (bandwidth and not audio_group and target.scheme in ("http", "https")
                        and target.path.lower().endswith(".m3u8")
                        and (target.netloc == base.netloc or public_media_url(url))):
                    variants.append((int(bandwidth[1]), url))
        return [url for _, url in sorted(variants)]

    def _playlist_text(self, url: str, referer: str) -> str:
        if not self._is_hls(url):
            return ""
        try:
            response = subprocess.run(
                [self._ffmpeg_executable(), "-nostdin", "-v", "error", "-rw_timeout", "8000000",
                 "-user_agent", BROWSER_UA, *(["-referer", referer] if referer else []),
                 "-f", "data", "-i", url,
                 "-map", "0:0", "-c", "copy", "-f", "data", "-"],
                capture_output=True, timeout=12)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return ""
        return response.stdout.decode("utf-8-sig", "replace") if response.returncode == 0 else ""

    @staticmethod
    def _playlist_duration(playlist: str) -> float:
        lines = [line.strip() for line in playlist.splitlines() if line.strip()]
        if not lines or lines[0] != "#EXTM3U" or "#EXT-X-ENDLIST" not in lines:
            return 0.0
        durations = [line.partition(":")[2].partition(",")[0]
                     for line in lines if line.startswith("#EXTINF:")]
        try:
            values = [float(value) for value in durations]
            if any(not math.isfinite(value) or value < 0 for value in values):
                return 0.0
            return math.fsum(values)
        except (ValueError, OverflowError):
            return 0.0

    def _stream_candidates(self, master_url: str, referer: str) -> dict[str, Optional[str]]:
        """Inputs to try, cheapest first: low-bandwidth variants, then the URL itself.
        With the text of the playlist where it has been read (None: not yet)."""
        if not self._is_hls(master_url):
            return {master_url: ""}      # a plain media file (mp4, webm, ...)
        master = self._playlist_text(master_url, referer)
        candidates = dict.fromkeys(self._master_variants(master_url, master))
        variant = LOW_VARIANTS.get((urlparse(master_url).hostname or "").removeprefix("www."))
        if variant:
            candidates.setdefault(urljoin(master_url, variant))
        candidates.setdefault(master_url, master)
        return candidates

    def _open_stream(self, job: Job) -> None:
        started = time.perf_counter()
        probe = shutil.which("ffprobe")
        with job.lock:
            job.status = "downloading"
            job.message = "영상 길이 확인 중…"
        referer = job.referer
        source = job.source_url
        short = False
        for url, playlist in self._stream_candidates(job.source_url, referer).items():
            # A complete media playlist already provides duration. Probing its media
            # would download initial segments again before the decoder can start.
            if playlist is None:
                playlist = self._playlist_text(url, referer)
            duration = self._playlist_duration(playlist)
            method = "playlist"
            if not duration:
                if not probe:
                    raise RuntimeError("ffprobe를 찾을 수 없습니다")
                method = "ffprobe"
                try:
                    result = subprocess.run(
                        [probe, "-v", "error", *self._media_input(url, referer), "-show_entries",
                         "format=duration", "-of", "default=noprint_wrappers=1:nokey=1"],
                        capture_output=True, timeout=25)
                    duration = float(result.stdout.strip()) if result.returncode == 0 else 0.0
                except (ValueError, subprocess.TimeoutExpired):
                    continue
            if 0 < duration < float("inf"):
                if too_short(duration, job.player_duration):
                    short = True
                    continue
                with job.lock:
                    job.duration = duration
                    job.stream_input = url
                    job.message = ""
                    job.status = "processing"
                parts = urlparse(url).path.split("/")
                variant = parts[-2] if len(parts) > 1 else ""
                kind = ("HLS variant " + (variant if re.fullmatch(r"[0-9]+p", variant) else "playlist")
                        if self._is_hls(url) else "media file")
                info(f"YouTubeSubs: {job.video_id} selected {kind} "
                     f"in {time.perf_counter() - started:.1f}s ({method}), {duration / 60:.1f} min")
                return
        if short:
            info(f"YouTubeSubs: {job.video_id} stream is shorter than the video; asking for another")
            with job.lock:
                job.wrong_media = source
            raise RuntimeError("재생 중인 영상의 주소를 찾지 못했습니다")
        raise RuntimeError("재생 중인 영상 스트림을 열지 못했습니다 (길이 확인 실패). "
                           "사이트가 외부 접속을 막고 있을 수 있습니다.")

    def _close_streams(self) -> None:
        with self.lock:
            buffers = [buffer for job in self.jobs.values()
                       for buffer in (job.stream_audio, job.seek_audio) if buffer is not None]
        for buffer in buffers:
            buffer.close()

    def _stream_buffer(self, job: Job, first: int, last: int, duration: int,
                       restart: bool) -> StreamAudioBuffer:
        # The player handed over a new stream URL (its signed URL expired, or it switched
        # streams): drop buffers of the old URL, including an old 401/403 denial.
        for name in ("stream_audio", "seek_audio"):
            old = getattr(job, name)
            if old is not None and old.source != job.stream_input:
                old.close()
                setattr(job, name, None)
                info(f"YouTubeSubs: {job.video_id} dropped audio of the previous stream URL")
        primary = job.stream_audio
        seek = job.seek_audio
        downloaded = primary.received_through() if primary else 0.0
        if primary and downloaded >= last / SAMPLE_RATE:
            return primary
        if seek and seek.start <= first < last <= seek.end:
            return seek
        if not job.media_mode or first / SAMPLE_RATE >= downloaded + STREAM_SEEK_GAP_SEC:
            # Keep the main sequential download, but jump ahead for an uncached seek. YouTube
            # links open quickly anywhere: always read just to the end of the block.
            # A known access denial remains an error until the user chooses Retry.
            if not restart and any(buffer and buffer.denied_at is not None for buffer in (primary, seek)):
                raise StreamAccessError("영상 서버가 오디오 접근을 거부했습니다 (401/403).")
            if seek:
                seek.close()
                job.seek_audio = None
            block_samples = BLOCK_SEC * SAMPLE_RATE
            limit = min(duration, max(last, (first // block_samples + 1) * block_samples))
            seek = StreamAudioBuffer(self._stream_command(job, first, limit),
                                     job.stream_input, first, limit)
            job.seek_audio = seek
            info(f"YouTubeSubs: {job.video_id} started seek audio at {first / SAMPLE_RATE:.2f}s")
            return seek
        if primary is None:
            primary = StreamAudioBuffer(self._stream_command(job, 0, duration),
                                        job.stream_input, 0, duration)
            job.stream_audio = primary
            info(f"YouTubeSubs: {job.video_id} started whole-stream audio ({job.duration:.1f}s)")
        return primary

    def _read_stream_window(self, job: Job, start: float, end: float) -> np.ndarray:
        first, last = int(start * SAMPLE_RATE), int(end * SAMPLE_RATE)
        duration = int(job.duration * SAMPLE_RATE)
        with job.lock:
            restart = job.restart_stream
            job.restart_stream = False
            job.status = "processing"
            job.message = "스트림 오디오 받는 중…" if job.media_mode else "음성 받는 중..."
        buffer = self._stream_buffer(job, first, last, duration, restart)
        with job.lock:
            job.window_audio = buffer
            if job.media_mode:
                job.message = ("재생 위치 오디오 받는 중…" if buffer.start
                               else "전체 스트림 오디오 받는 중…")
        should_resume = buffer.interrupted or (restart and buffer.denied_at is not None)
        if should_resume and buffer.received_through() < end:
            if buffer.missing >= 3:         # this part of the stream is gone for good
                buffer.add_silence(10)
            offset = int(round(buffer.received_through() * SAMPLE_RATE))
            buffer.restart(self._stream_command(job, offset, buffer.end))
            info(f"YouTubeSubs: {job.video_id} resumed stream audio at {offset / SAMPLE_RATE:.2f}s")
        try:
            pcm = buffer.read(first, last, allow_short_tail=last >= duration - SAMPLE_RATE // 20)
        except StreamAccessError:
            raise
        except (TimeoutError, RuntimeError) as e:
            buffer.stop()
            buffer.interrupted = True
            raise StreamReadError(str(e)) from e
        with job.lock:
            job.message = "일본어 인식 및 한국어 번역 중…"
        return np.frombuffer(pcm, dtype=np.int16)

    @staticmethod
    def _ffmpeg_executable() -> str:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg를 찾을 수 없습니다")
        return ffmpeg

    def _stream_command(self, job: Job, start: int, end: int) -> list[str]:
        seek = ["-ss", str(start / SAMPLE_RATE)] if start else []
        source = (self._media_input(job.stream_input, job.referer) if job.media_mode else
                  ["-rw_timeout", "8000000", "-user_agent", job.link_agent, *FFMPEG_PIECES,
                   "-i", job.stream_input])
        return [self._ffmpeg_executable(), "-nostdin", "-loglevel", "warning", *seek, *source,
                "-t", str((end - start) / SAMPLE_RATE), "-map", "0:a:0",
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]

    def _step(self, job: Job) -> None:
        """Do one unit of work: recognise a window, or retry lines left in Japanese."""
        start = job.next_start()
        if (start is None or job.ahead() >= RETRY_AHEAD_SEC) and self._retry_untranslated(job):
            return
        if start is None:
            with job.lock:
                complete = bool(len(job.covered) == 1 and job.covered[0][0] <= 0.05
                                and job.covered[0][1] >= job.duration - 0.05)
                job.status = ("done" if complete else "ready") if job.next_start() is None else "processing"
                if self.engines.cloud and any(c.get("q") == "ja" for c in job.cues):
                    # Lines still in Japanese: keep the job alive (while watched) and try
                    # Groq again when the retry time comes.
                    job.status = "processing"
                    job.stream_retry_at = max(job.stream_retry_at, job.ja_retry_at)
                job.message = ""
                job.work_range = None
                job.window_audio = None
                if job.status == "done":
                    job.audio = None
                    if job.audio_path is not None:
                        job.audio_path.unlink(missing_ok=True)
                        job.audio_path = None
            self._save(job)
            info(f"YouTubeSubs: {job.video_id} {job.status} ({len(job.cues)} cues)")
            return
        self._process_window(job, start)

    def _retry_untranslated(self, job: Job) -> bool:
        """Translate again lines kept in Japanese after Groq failed. Returns True if any got Korean.

        Nearest to the viewer first. When Groq still fails, waits JA_RETRY_SEC before the next try.
        Limits and network failures are retried for as long as it takes; a line the models answered
        JA_TRIES times without translating stays Japanese ("kept"), so it stops costing requests.
        """
        if not self.engines.cloud or time.monotonic() < job.ja_retry_at:
            return False
        with job.lock:
            todo = [c for c in job.cues if c.get("q") == "ja"]
            if not todo:
                return False
            todo = sorted(todo, key=lambda c: (c["s"] < job.want_pos - 1.0, abs(c["s"] - job.want_pos)))
            todo = sorted(todo[:JA_RETRY_BATCH], key=lambda c: c["s"])
            before = [c for c in job.cues if c["s"] < todo[0]["s"] and c.get("q") not in ("ja", "kept")]
            context = [(c["ja"], c.get("ko", "")) for c in before[-3:]]
        kos, tags = self.engines.translate_lines([c["ja"] for c in todo], context)
        fixed, changed = 0, {}
        for c, ko, tag in zip(todo, kos, tags):
            if tag == "llm":
                changed[id(c)] = {**c, "ko": ko, "q": "llm"}
                fixed += 1
            elif tag == "none":
                tries = c.get("n", 0) + 1
                changed[id(c)] = {**c, "n": tries, "q": "kept" if tries >= JA_TRIES else "ja"}
        if changed:
            with job.lock:
                job.cues = [changed.get(id(c), c) for c in job.cues]
            self._save(job)
        if not fixed:
            job.ja_retry_at = time.monotonic() + JA_RETRY_SEC
            return False
        info(f"YouTubeSubs: {job.video_id}: translated {fixed} lines left in Japanese")
        return True

    def _process_window(self, job: Job, start: float) -> None:
        # Short only where the viewer is waiting, not when filling a hole further back.
        first_window = (job.playback_anchor is None
                        or abs(start - max(job.playback_anchor, job.block_bounds()[0])) <= 0.05)
        end = min(start + (FIRST_WINDOW_SEC if first_window else WINDOW_SEC), job.duration)
        block_end = (int(start // BLOCK_SEC) + 1) * BLOCK_SEC
        end = min(end, block_end)
        with job.lock:
            # Don't re-process audio that is covered already, or being processed right now.
            for a, _b in job.covered + job.busy:
                if start < a < end:
                    end = a
            mine = [start, end]
            job.busy = job.busy + [mine]
        try:
            self._make_window(job, start, end)
        finally:
            with job.lock:
                job.busy = [r for r in job.busy if r is not mine]

    def _make_window(self, job: Job, start: float, end: float) -> None:
        is_last = end >= job.duration - 0.05
        work_range = (round(start, 2), round(end, 2))
        with job.lock:
            job.status = "processing"
            if job.work_range != work_range:
                job.work_range = work_range
                job.work_started_at = time.perf_counter()
                job.window_audio = None
            t_fetch = job.work_started_at
            job.message = "일본어 인식 및 한국어 번역 중…"
        a_i, b_i = int(start * SAMPLE_RATE), int(end * SAMPLE_RATE)
        if job.stream_input:
            with job.audio_lock:
                audio = self._read_stream_window(job, start, end)
            job.link_failures = 0
        elif job.audio is None and job.audio_path is not None:
            audio = self._decode_file_window(job, start, end)
        else:
            audio = job.audio[a_i:b_i]
        fetch_t = time.perf_counter() - t_fetch
        chunk = audio.astype(np.float32) / 32768.0

        t0 = time.perf_counter()
        # Zero-length pieces are Whisper repetition hallucinations.
        segs = [s for s in self.engines.transcribe(chunk)
                if s.text.strip() and s.end - s.start >= 0.2]
        asr_t = time.perf_counter() - t0

        # Choose where this window really ends: after the last finished sentence,
        # so the next window starts at a sentence boundary.
        cut = end
        if not is_last and segs and end - start > 5:
            win = end - start
            final_idx = [i for i, s in enumerate(segs)
                         if SENTENCE_END_RE.search(s.text.strip()) and s.end > win * 0.4]
            if final_idx:
                keep = final_idx[-1] + 1
            else:
                keep = len(segs) - 1 if segs[-1].end > win - 1.5 else len(segs)
                keep = max(keep, 1)
            if keep < len(segs):
                cut = start + segs[keep].start
                segs = segs[:keep]
            else:
                cut = start + max(segs[-1].end, 0.0) if segs[-1].end > win - 1.5 else end
            cut = min(end, max(cut, start + 2.0))

        # Lines from word times when Groq gave them (its segment times are often placeholders).
        words = [w for s in segs for w in (getattr(s, "words", None) or [])]
        sentences = words_to_lines(words, start) if words else self._merge(segs, start)
        if sentences:
            sentences = self._align_cue_starts(sentences, chunk, start)
        with job.lock:
            before = [c for c in job.cues if c["s"] < start]
            prev_ja = before[-1]["ja"] if before else None
            context = [(c["ja"], c.get("ko", "")) for c in before[-3:]]
        t1 = time.perf_counter()
        kept = []
        fillers = 0
        for s_start, s_end, ja in sentences:
            if ja == prev_ja:  # Whisper repeated the previous sentence
                continue
            prev_ja = ja
            if is_filler(ja):  # no subtitle and no translation request
                fillers += 1
                continue
            kept.append((s_start, s_end, ja))
        kos, tags = self.engines.translate_lines([ja for _, _, ja in kept], context)
        new_cues = [{"s": round(s_start, 2), "e": round(s_end, 2), "ja": ja, "ko": ko,
                     **({"q": "ja", "n": 1} if tag == "none" else {"q": tag})}
                    for (s_start, s_end, ja), ko, tag in zip(kept, kos, tags)]
        tr_t = time.perf_counter() - t1

        with job.lock:
            job.cues = sorted(
                [c for c in job.cues if not (start - 0.01 <= c["s"] < cut)] + new_cues,
                key=lambda c: c["s"])
            job.add_covered(start, cut)
            if job.work_range == work_range:    # otherwise the viewer's new place is being made
                job.message = ""
                job.work_range = None
                job.window_audio = None
        self._save(job)
        span = cut - start
        info(f"YouTubeSubs: {job.video_id} {start:7.1f}-{cut:7.1f}s: {len(new_cues)} cues"
             f"{f' (+{fillers} sounds skipped)' if fillers else ''} "
             f"(asr {self.engines.last_asr}, mt {self.engines.last_mt}), "
             f"audio wait {fetch_t:.1f}s + asr {asr_t:.1f}s + translate {tr_t:.1f}s for {span:.0f}s audio "
             f"({span / max(fetch_t + asr_t + tr_t, 0.01):.1f}x realtime)")

    @staticmethod
    def _align_cue_starts(sentences, audio: np.ndarray, offset: float) -> list:
        speech = speech_regions(audio, min_silence_ms=350, pad_ms=80)
        intervals = [(offset + span["start"] / SAMPLE_RATE,
                      offset + span["end"] / SAMPLE_RATE) for span in speech]
        aligned = []
        for start, end, text in sentences:
            for speech_start, speech_end in intervals:
                if speech_start >= end:
                    break
                if min(end, speech_end) - max(start, speech_start) >= 0.4:
                    start = max(start, speech_start)
                    break
            aligned.append((start, end, text))
        return aligned

    @staticmethod
    def _merge(segs, offset: float) -> list:
        """Join Whisper pieces into sentences: [(start, end, text)]."""
        out = []
        cur = None
        for s in segs:
            text = s.text.strip()
            a, b = offset + s.start, offset + s.end
            if cur is not None:
                gap = a - cur[1]
                if (gap > MERGE_GAP_SEC or SENTENCE_END_RE.search(cur[2])
                        or len(cur[2]) + len(text) > MAX_SENTENCE_CHARS):
                    out.append(tuple(cur))
                    cur = None
            if cur is None:
                cur = [a, b, text]
            else:
                cur[1] = b
                cur[2] += text
        if cur is not None:
            out.append(tuple(cur))
        return out


# --------------------------------------------------------------------------- HTTP

def load_access_token() -> str:
    """A persistent random token, so an installed phone script keeps working after restarts."""
    import secrets
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{12,64}", token):
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(12)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


def lan_addresses() -> list:
    """Private IPv4 addresses other devices can reach this one at, the default-route one first.

    Link-local (169.254.x) and loopback addresses are skipped.
    """
    def usable(addr: str) -> bool:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        return ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local

    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # UDP connect sends nothing; picks the default route
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        import psutil
        for name, addrs in psutil.net_if_addrs().items():
            if "loopback" in name.lower():
                continue
            found += [a.address for a in addrs if a.family == socket.AF_INET]
    except Exception:
        pass
    out = []
    for addr in found:
        if usable(addr) and addr not in out:
            out.append(addr)
    return out


# --------------------------------------------------------------------------- extensions
# ARIA_PLUGINS="package.module,..." imports extra modules at start-up. A module can:
#   - append fn(manager, page_url, media_url) -> dict | None to hooks.SUBS_HOOKS: a dict is sent as
#     the /subs answer instead of making subtitles (None = carry on normally);
#   - add "/path": fn(handler, query) to hooks.ROUTES for extra GET endpoints;
#   - append fn(keep_days) -> (files, bytes) to hooks.CLEANUP_HOOKS: run with the start/exit
#     cleanup to delete the plugin's own files older than keep_days;
#   - add words to hooks.SOUND_WORDS or hosts to hooks.LOW_VARIANTS (see hooks.py);
#   - append fn(lines) -> str to groq_client.PROMPT_EXTRAS (text added to the translation
#     instructions) or set groq_client.GLOSSARY_ENTRIES.


def load_plugins() -> None:
    import importlib
    for name in filter(None, (n.strip() for n in os.environ.get("ARIA_PLUGINS", "").split(","))):
        try:
            importlib.import_module(name)
            info(f"plugin loaded: {name}")
        except Exception as e:
            warning(f"plugin {name} failed to load: {e}")


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        """Browsers drop requests all the time (page closed, video changed): no traceback on screen."""
        e = sys.exc_info()[1]
        if not isinstance(e, (ConnectionError, TimeoutError)):
            error(f"YouTubeSubs: request failed: {type(e).__name__}: {e}")


class Handler(BaseHTTPRequestHandler):
    manager: JobManager = None  # set in main()
    token: str = ""

    def log_message(self, fmt, *args):  # keep the console quiet
        # Request queries can contain a media URL.
        return

    def _authorized(self, query: dict) -> bool:
        """Loopback (this device's own browser) needs no token."""
        import hmac
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return True
        given = (query.get("k") or [""])[0] or self.headers.get("X-ARIA-Token", "")
        return bool(self.token) and hmac.compare_digest(given.encode(), self.token.encode())

    def _from_other_page(self, page: str) -> bool:
        """A request made by an unrelated web page rather than by the userscript.

        Any page can send GETs to 127.0.0.1. The userscript's own requests carry no web origin,
        or that of the page the subtitles are for."""
        if (self.headers.get("Sec-Fetch-Site") == "cross-site"
                and self.headers.get("Sec-Fetch-Mode") in ("no-cors", "navigate")):
            return True
        origin = self.headers.get("Origin", "")
        return (origin.startswith(("http://", "https://")) and origin not in YOUTUBE_ORIGINS
                and origin != page_referer(page).rstrip("/"))

    def _userscript(self) -> None:
        try:
            body = USERSCRIPT_PATH.read_text(encoding="utf-8")
        except OSError:
            self._json(404, {"error": "userscript not found"})
            return
        host = self.headers.get("Host", f"127.0.0.1:{PORT}")
        if not re.fullmatch(r"[A-Za-z0-9.\-]+(?::\d{1,5})?|\[[0-9a-fA-F:]+\](?::\d{1,5})?", host):
            host = f"127.0.0.1:{PORT}"
        loopback = self.client_address[0] in ("127.0.0.1", "::1")
        if EXTRA_MATCH:
            extra = "".join(f"// @match        {m}\n" for m in EXTRA_MATCH)
            body = body.replace("// @run-at", extra + "// @run-at", 1)
        body = (body.replace("__ARIA_SERVER__", f"http://{host}")
                    .replace("__ARIA_TOKEN__", "" if loopback else self.token)
                    .replace("__ARIA_CONNECT_HOST__", host.rsplit(":", 1)[0].strip("[]")))
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin in YOUTUBE_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self):
        url = urlparse(self.path)
        if not self._authorized(parse_qs(url.query)):
            self._json(403, {"error": "forbidden", "message": "접속 토큰이 맞지 않습니다. 스크립트를 다시 설치하세요."})
            return
        if url.path == "/health":
            engines = self.manager.engines
            self._json(200, {"ok": True, "ready": self.manager.ready.is_set(),
                             "error": self.manager.load_error,
                             "cloud": engines.cloud, "groq": engines.groq.status(),
                             "youtube_links": self.manager.use_links,
                             "glossary": groq_client.GLOSSARY_MODE,
                             "last_asr": engines.last_asr, "last_mt": engines.last_mt})
            return
        if url.path == "/jobs":
            # Diagnostics: what the worker sees (job keys only, no page URLs).
            now = time.time()
            with self.manager.lock:
                jobs = list(self.manager.jobs.values())
            self._json(200, {"jobs": [{
                "key": j.video_id, "status": j.status, "playing": j.playing,
                "position": round(j.want_pos, 1), "ready_ahead": round(j.ahead(), 1),
                "seconds_since_poll": round(now - j.last_poll, 1), "cues": len(j.cues),
            } for j in sorted(jobs, key=lambda j: -j.last_poll)]})
            return
        if url.path == "/subs" and not ALLOW_DESKTOP and \
                not MOBILE_UA_RE.search(self.headers.get("User-Agent", "")) and \
                parse_qs(url.query).get("touch") != ["1"]:
            # A desktop browser: no job is created, so nothing is downloaded or sent to Groq.
            self._json(200, {"status": "disabled", "message": "이 브라우저에서는 자막이 꺼져 있습니다",
                             "cues": [], "covered": [], "duration": 0, "progress": {}})
            return
        if url.path == "/subs":
            q = parse_qs(url.query)
            page = (q.get("url") or [""])[0]
            if page:
                resolved = resolve_source(page)
                if not resolved:
                    self._json(400, {"error": "unsupported url"})
                    return
                key, source = resolved
            else:
                self._json(400, {"error": "missing url"})
                return
            if self._from_other_page(page):
                self._json(403, {"error": "forbidden", "message": "다른 웹페이지에서 온 요청입니다"})
                return
            if (q.get("off") or ["0"])[0] == "1":
                # The viewer turned subtitles off: stop working on this video now.
                self._json(200, {"status": "off", "stopped": self.manager.stop(key)})
                return
            def seconds(name: str) -> float:
                try:
                    value = float((q.get(name) or ["0"])[0])
                except ValueError:
                    return 0.0
                return value if math.isfinite(value) else 0.0

            t = seconds("t")
            # YouTube audio always comes from yt-dlp; other sites may send the stream their
            # player is playing, used when it points to a public host.
            raw_media = (q.get("media") or [""])[0]
            media = "" if VIDEO_ID_RE.match(key) else public_media_url(raw_media)
            playing = (q.get("playing") or ["1"])[0] != "0"
            retry = (q.get("retry") or ["0"])[0] == "1"
            for hook in SUBS_HOOKS:
                answer = hook(self.manager, page, media)
                if answer is not None:
                    self._json(200, answer)
                    return
            data = self.manager.poll(key, t, source, media, playing, retry,
                                     referer=page_referer(source), player_duration=seconds("dur"))
            if (q.get("win") or ["0"])[0] == "1":
                # Mobile clients poll every second: send only cues near the viewer.
                lo, hi = t - CUE_WINDOW_BEHIND, t + CUE_WINDOW_AHEAD
                data["cues"] = [c for c in data["cues"] if c["e"] >= lo and c["s"] <= hi]
                data["window"] = [round(lo, 2), round(hi, 2)]
            self._json(200, data)
            return
        if url.path in ROUTES:
            ROUTES[url.path](self, parse_qs(url.query))
            return
        if url.path == "/aria.user.js":
            # Opening this in the browser lets Tampermonkey / Userscripts install the script,
            # preconfigured with this server's address (and the token for Wi-Fi devices).
            self._userscript()
            return
        self._json(404, {"error": "not found"})


# --------------------------------------------------------------------------- cleanup
# Nothing but the program and settings is meant to outlive a session: logs and temporary
# audio are deleted when the server stops (Ctrl+C, Termux closed) and again at the next
# start in case it was killed. Set ARIA_KEEP_FILES=1 to keep them.

LOG_DIR = PROJECT_ROOT / "logs"


# Finished subtitles (cache/youtube/<id>.json) are kept across restarts so a video watched
# again needs no recognition or translation; ones unused for SUBS_KEEP_DAYS are removed.
SUBS_KEEP_DAYS = 7


def _session_files() -> list:
    files = []
    for pattern_dir, patterns in ((LOG_DIR, ("*.log",)),
                                  (CACHE_DIR, ("*.tmp",)),
                                  (TMP_DIR, ("*",))):
        if pattern_dir.is_dir():
            for pat in patterns:
                files += [p for p in pattern_dir.glob(pat) if p.is_file()]
    if CACHE_DIR.is_dir():
        too_old = time.time() - SUBS_KEEP_DAYS * 86400
        files += [p for p in CACHE_DIR.glob("*.json") if p.is_file() and p.stat().st_mtime < too_old]
    return files


def _current_log_files() -> set:
    from ..logger import get_logger
    return {Path(h.file_path).resolve() for h in get_logger().handlers if hasattr(h, "file_path")}


def cleanup_session_files(keep_current_log: bool) -> tuple:
    """Delete logs / subtitle records / temp audio. Returns (files, bytes) removed."""
    if os.environ.get("ARIA_KEEP_FILES") == "1":
        return 0, 0
    keep = _current_log_files() if keep_current_log else set()
    if not keep_current_log:
        # Stop writing to log files first so nothing is recreated after deletion.
        from ..logger import get_logger
        lg = get_logger()
        for h in list(lg.handlers):
            if hasattr(h, "file_path"):
                lg.removeHandler(h)
    count = size = 0
    for p in _session_files():
        try:
            if p.resolve() in keep:
                continue
            s = p.stat().st_size
            p.unlink()
            count += 1
            size += s
        except OSError:
            pass  # in use by another process; removed next time
    for hook in CLEANUP_HOOKS:          # plugins' own old files (same age limit)
        try:
            c, b = hook(SUBS_KEEP_DAYS)
            count += c
            size += b
        except Exception as e:
            warning(f"cleanup hook failed: {e}")
    return count, size


_exit_cleaned = threading.Event()


def _cleanup_at_exit(*_args) -> None:
    if not _exit_cleaned.is_set():
        _exit_cleaned.set()
        cleanup_session_files(keep_current_log=False)


def _install_exit_cleanup() -> None:
    import atexit
    atexit.register(_cleanup_at_exit)


def _stop_with_terminal(server) -> None:
    """Shut the server down when the terminal it was started from goes away.

    Closing a Termux session (or Termux itself) does not kill a process that never reads
    its terminal: it is re-parented to init and keeps the port, so the next `aria` finds
    the server "already running". Hang-up signals and a changed parent stop it instead.
    ARIA_DETACHED=1 (a server started on purpose without a terminal) skips this.
    """
    if os.environ.get("ARIA_DETACHED") == "1" or not hasattr(os, "getppid"):
        return
    import signal

    def stop(*_args):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    parent = os.getppid()
    if parent == 1:
        return

    def watch():
        while os.getppid() == parent:
            time.sleep(2)
        info("YouTubeSubs: terminal closed; stopping")
        stop()

    threading.Thread(target=watch, daemon=True, name="YouTubeSubs_parent").start()


def main() -> None:
    # Take the port first: if another server is already running, leave its files alone
    # (no start-up cleanup, no exit cleanup) and quit.
    try:
        server = Server((HOST, PORT), Handler)   # requests wait until serve_forever
    except OSError as e:
        print("자막 서버가 이미 켜져 있습니다")
        info(f"YouTubeSubs: port {PORT} in use: {e}")
        sys.exit(1)
    load_plugins()                      # before the cleanup: plugins may add CLEANUP_HOOKS
    removed, freed = cleanup_session_files(keep_current_log=True)
    if removed:
        info(f"YouTubeSubs: removed {removed} leftover files ({freed / 1e6:.1f} MB) from the last session")
    _install_exit_cleanup()
    engines = Engines()
    manager = JobManager(engines)
    Handler.manager = manager
    Handler.token = load_access_token() if LAN_MODE else ""
    if engines.cloud:
        print("자막 서버 켜짐 (끄려면 Ctrl+C)", flush=True)
    else:
        print("Groq 키가 없어 자막을 만들 수 없습니다 (~/.config/realtime-subtitles/groq_key.txt)")
    if LAN_MODE:
        print("Wi-Fi 모드: 다른 기기에서 이 주소를 여세요 (남에게 공유 금지)")
        for a in lan_addresses() or ["<이 기기의 IP 주소>"]:
            print(f"  http://{a}:{PORT}/aria.user.js?k={Handler.token}")
    info(f"YouTubeSubs: listening on http://{HOST}:{PORT}")
    _stop_with_terminal(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        # start.sh took the wake lock; Termux stays open after Ctrl+C, so give it back.
        unlock = shutil.which("termux-wake-unlock")
        if unlock:
            subprocess.Popen([unlock], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        server.server_close()
        manager._close_streams()
        try:
            print("자막 서버 꺼짐")
        except OSError:
            pass                        # the terminal is already gone


if __name__ == "__main__":
    main()
