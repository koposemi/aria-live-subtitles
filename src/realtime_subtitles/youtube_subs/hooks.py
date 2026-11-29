"""Extension points, in their own module so the server (run as __main__) and plugins share them.

  SUBS_HOOKS: fn(manager, page_url, media_url) -> dict | None   a dict answers /subs instead
  ROUTES:     {"/path": fn(handler, query)}                     extra GET endpoints
Translation-prompt extras and the glossary live in groq_client (PROMPT_EXTRAS, GLOSSARY_ENTRIES).
"""
SUBS_HOOKS: list = []
ROUTES: dict = {}
