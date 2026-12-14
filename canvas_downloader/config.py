"""Configuration loaded from environment variables and an optional .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines; existing env vars win)."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key, val)


@dataclass
class Config:
    canvas_url: str = "https://gatech.instructure.com"
    canvas_token: str = ""
    canvas_cookie: str = ""  # Cookie header from a logged-in browser (alternative to a token)
    output_dir: Path = Path("CanvasArchive")
    # Gradescope: either email/password (works only if you set a Gradescope
    # password) or a Cookie header copied from a logged-in browser (works with SSO).
    gradescope_email: Optional[str] = None
    gradescope_password: Optional[str] = None
    gradescope_cookie: Optional[str] = None
    gradescope_url: str = "https://www.gradescope.com"
    # Upper limits. The actual number of parallel downloads adapts to how the servers
    # respond (see throttle.py); these only cap it.
    workers: int = 32           # file downloads at once (all courses together)
    parallel_courses: int = 5   # courses (and Gradescope courses) processed at once
    parallel_videos: int = 8    # video downloads at once (all courses together)
    fixed_parallel: bool = False  # True: always use the caps, don't adapt
    skip: set[str] = field(default_factory=set)

    @classmethod
    def from_env(cls, env_file: Optional[Path] = None) -> "Config":
        load_dotenv(env_file or Path(".env"))
        g = os.environ.get
        return cls(
            canvas_url=(g("CANVAS_URL") or cls.canvas_url).rstrip("/"),
            canvas_token=g("CANVAS_TOKEN", ""),
            canvas_cookie=g("CANVAS_COOKIE", ""),
            output_dir=Path(g("OUTPUT_DIR", "CanvasArchive")).expanduser(),
            gradescope_email=g("GRADESCOPE_EMAIL") or None,
            gradescope_password=g("GRADESCOPE_PASSWORD") or None,
            gradescope_cookie=g("GRADESCOPE_COOKIE") or None,
            gradescope_url=(g("GRADESCOPE_URL") or cls.gradescope_url).rstrip("/"),
            workers=int(g("WORKERS", "32")),
            parallel_courses=int(g("PARALLEL_COURSES", "5")),
            parallel_videos=int(g("PARALLEL_VIDEOS", "8")),
            fixed_parallel=g("FIXED_PARALLEL", "").lower() in ("1", "true", "yes"),
        )

    @property
    def gradescope_configured(self) -> bool:
        return bool(self.gradescope_cookie or (self.gradescope_email and self.gradescope_password))
