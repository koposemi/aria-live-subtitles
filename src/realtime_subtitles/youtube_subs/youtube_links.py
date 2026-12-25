"""
Links to the sound of YouTube videos, found with yt-dlp inside the server.

Run as a command, yt-dlp starts from nothing for every video (new program, new visitor, the web
page again) and downloads the whole file before the first subtitle can be made. Here one visitor
is kept, like a browser moving from video to video, and only the player's answer is asked for: a
link takes about 0.4 s. ffmpeg then reads the sound straight from it, from the viewer's position on.

YouTube refuses the sound (HTTP 403 after the first piece) to about one visitor in three, whatever
the video. So a new visitor is tried out first, and one that works is kept for the next start too.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

from ..logger import info

# YouTube slows a request for a whole long file down to 12 KB/s, but sends pieces at full speed.
FFMPEG_PIECES = ["-request_size", "1000000", "-initial_request_size", "100000"]
# Sound only when there is any, otherwise the smallest full file. Original language first, then
# small size: "worstaudio" picks a dubbed track on videos with several audio languages.
FORMAT, FORMAT_SORT = "bestaudio[acodec=opus]/bestaudio/best", ["lang", "+size", "+br", "+res"]
VISITOR_URL = "https://www.youtube.com/youtubei/v1/visitor_id?prettyPrint=false"
VISITOR_CLIENT = {"clientName": "WEB", "clientVersion": "2.20251201.01.00", "hl": "en"}
VISITOR_TRIES = 6
TIMEOUT_SEC = 10


class LinkError(RuntimeError):
    """No link; the text says why."""


class Link(NamedTuple):
    url: str
    agent: str          # the User-Agent that goes with the link
    duration: float
    language: str       # "" when YouTube doesn't say
    size: int           # bytes, 0 when not known


class _Silent:
    def debug(self, message: str) -> None:
        pass
    info = warning = error = debug


class YouTubeLinks:
    def __init__(self, visitor_file: Path) -> None:
        self.visitor_file = visitor_file
        self.visitor = ""           # YouTube's id for the visitor in use
        self.trusted = False        # that visitor is known to get the sound
        self.ydl = None             # yt-dlp acting as that visitor
        self.lock = threading.Lock()

    def prepare(self) -> bool:
        """Load yt-dlp now, not while a viewer waits. False: links can't be used here; they need
        yt-dlp as a Python module, and an ffmpeg (8 or later) that can ask for pieces."""
        try:
            self.visitor = self.visitor_file.read_text(encoding="utf-8").strip()
            self.trusted = bool(self.visitor)
        except (OSError, ValueError):
            pass
        try:
            r = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-h", "protocol=http"],
                               capture_output=True, timeout=20)
            if b"initial_request_size" not in r.stdout:
                raise RuntimeError("ffmpeg is too old")
            self.ydl = self._session(self.visitor)
            return True
        except Exception as e:      # whatever is wrong with yt-dlp or ffmpeg: there is another way
            info(f"YouTubeSubs: YouTube sound is downloaded as files ({type(e).__name__}: {e})")
            return False

    def get(self, video_id: str, doubt: bool = False) -> Link:
        """doubt: the last link was refused, so make sure that the visitor still gets the sound."""
        with self.lock:
            if doubt:
                self.trusted = False
            for _ in range(VISITOR_TRIES):
                kept = bool(self.visitor)
                if not kept:
                    self.visitor, self.trusted = self._new_visitor(), False
                    self.ydl = self._session(self.visitor)
                try:
                    link = self._find(video_id)
                except LinkError:
                    self.visitor = ""
                    if kept:
                        continue            # the visitor may be too old
                    raise
                if self.trusted:
                    return link
                if self._gets_sound(link):
                    self.trusted = True
                    self.visitor_file.write_text(self.visitor, encoding="utf-8")
                    return link
                self.visitor = ""
            raise LinkError("YouTube refused every visitor")

    @staticmethod
    def _new_visitor() -> str:
        request = urllib.request.Request(
            VISITOR_URL, data=json.dumps({"context": {"client": VISITOR_CLIENT}}).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as r:
                return json.loads(r.read())["responseContext"]["visitorData"]
        except (OSError, ValueError, KeyError) as e:
            raise LinkError(f"no visitor id: {type(e).__name__}: {e}") from e

    @staticmethod
    def _session(visitor: str):
        from yt_dlp import YoutubeDL
        ydl = YoutubeDL({
            "quiet": True, "logger": _Silent(), "noprogress": True, "noplaylist": True, "cachedir": False,
            "socket_timeout": TIMEOUT_SEC, "extractor_retries": 1,
            "format": FORMAT, "format_sort": FORMAT_SORT,
            # Without a JavaScript engine yt-dlp asks as a client whose links need no decoding.
            "js_runtimes": {},
            "extractor_args": {"youtube": {
                "visitor_data": [visitor], "player_skip": ["webpage", "configs", "initial_data"],
                "skip": ["hls", "dash", "translated_subs"]}}})
        ydl.get_info_extractor("Youtube")
        return ydl

    def _find(self, video_id: str) -> Link:
        try:
            video = self.ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
            if video.get("is_live") or not video["protocol"].startswith("http"):
                raise LinkError("no direct link to the sound")
            return Link(video["url"], video["http_headers"]["User-Agent"], float(video["duration"]),
                        video.get("language") or "", video.get("filesize") or 0)
        except Exception as e:      # whatever goes wrong inside yt-dlp: there is another way
            raise LinkError(f"{type(e).__name__}: {e}") from e

    @staticmethod
    def _gets_sound(link: Link) -> bool:
        """Ask for the last bytes: a refused visitor gets only the first ones."""
        end = max(link.size, 2)
        request = urllib.request.Request(
            link.url, headers={"User-Agent": link.agent, "Range": f"bytes={end - 2}-{end - 1}"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as r:
                r.read()
            return True
        except urllib.error.HTTPError as e:
            return e.code != 403
        except OSError as e:
            raise LinkError(f"{type(e).__name__}: {e}") from e
