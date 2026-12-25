"""Extension points, in their own module so the server (run as __main__) and plugins share them.

  SUBS_HOOKS: fn(manager, page_url, media_url) -> dict | None   a dict answers /subs instead
  ROUTES:     {"/path": fn(handler, query)}                     extra GET endpoints
  CLEANUP_HOOKS: fn(keep_days) -> (files, bytes)               delete own old files at start/exit
  SOUND_WORDS: {"ドン", ...}                                    lines that are only these get no subtitle
  LOW_VARIANTS: {"cdn.example": "480p/video.m3u8"}             low-bandwidth playlist to try, next to
                                                               the one the player opened on that host
Translation-prompt extras and the glossary live in groq_client (PROMPT_EXTRAS, GLOSSARY_ENTRIES).
"""
SUBS_HOOKS: list = []
ROUTES: dict = {}
CLEANUP_HOOKS: list = []
SOUND_WORDS: set = set()
LOW_VARIANTS: dict = {}
