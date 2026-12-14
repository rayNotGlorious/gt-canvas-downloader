"""Shared helpers: filenames, HTTP session with retries, logging, JSON IO."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("canvas_downloader")

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WS = re.compile(r"\s+")
# Windows reserved device names – avoided so the archive is portable.
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name: Any, max_len: int = 120, default: str = "untitled") -> str:
    """Return a filesystem-safe, portable file/folder name."""
    s = unicodedata.normalize("NFKC", str(name or "")).strip()
    s = _INVALID.sub("_", s)
    s = _WS.sub(" ", s).strip(" .")
    if not s:
        s = default
    if s.upper().split(".")[0] in _RESERVED:
        s = "_" + s
    if len(s) > max_len:
        stem, dot, ext = s.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            s = stem[: max_len - len(ext) - 1].rstrip() + "." + ext
        else:
            s = s[:max_len].rstrip()
    return s


def unique_path(path: Path, taken: set[str]) -> Path:
    """Return a path not in `taken` (case-insensitive), adding ' (2)', ' (3)'… as needed."""
    candidate = path
    i = 2
    while str(candidate).lower() in taken:
        candidate = path.with_name(f"{path.stem} ({i}){path.suffix}")
        i += 1
    taken.add(str(candidate).lower())
    return candidate


def rel(target: Path, start_dir: Path) -> str:
    """Relative URL from a directory to a file, using forward slashes and URL quoting."""
    from urllib.parse import quote

    r = os.path.relpath(target, start_dir).replace(os.sep, "/")
    return quote(r, safe="/._-()~")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_text(path: Path, text: str) -> None:
    """Write a text file, leaving it untouched if the content is the same.

    (Keeps file dates stable, so unchanged pages aren't re-rendered to PDF.)
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists():
            with open(path, encoding="utf-8", newline="") as f:
                if f.read() == text:
                    return
    except (OSError, UnicodeDecodeError):
        pass
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:  # newline="": write line endings exactly as given
        f.write(text)
    tmp.replace(path)


def glob_escape(s: str) -> str:
    """Escape glob metacharacters in a literal file name ([ and ] appear in our names)."""
    import glob

    return glob.escape(s)


_SECRET_RE = re.compile(r"(/ks/|[?&]ks=|\bks[\"']?\s*[:=]\s*[\"']?|verifier=|access_token=|Bearer\s+)([A-Za-z0-9+/=_%|.\-]{12,})")


def redact(text: str) -> str:
    """Hide session tokens (Kaltura KS, Canvas verifiers/tokens) in text written to logs."""
    return _SECRET_RE.sub(lambda m: m.group(1) + "<redacted>", str(text))


class NotifyingRetry(Retry):
    """urllib3 Retry that tells the adaptive limiter about each retry (429/503/5xx/resets)."""

    def increment(self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None):
        from . import throttle

        throttle.on_retry(response=response, error=error)
        return super().increment(method, url, response, error, _pool, _stacktrace)


def make_session(user_agent: str = "canvas-archiver/1.0") -> requests.Session:
    s = requests.Session()
    retry = NotifyingRetry(
        total=5,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD", "POST"}),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=128)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers["User-Agent"] = user_agent
    return s


_dl_lock = threading.Lock()


def have_file(dest: Path, expected_size: Optional[int] = None) -> bool:
    """Already downloaded? (A size mismatch means an earlier download was cut short.)"""
    return dest.exists() and (expected_size is None or dest.stat().st_size == int(expected_size))


def download_stream(
    session: requests.Session,
    url: str,
    dest: Path,
    *,
    headers: Optional[dict] = None,
    expected_size: Optional[int] = None,
    overwrite: bool = False,
    timeout: int = 120,
    desc: Optional[str] = None,
    counted: bool = False,
    limiter: Any = None,
) -> bool:
    """Stream `url` to `dest` atomically (via dest.part). Returns True if the file exists afterwards.

    Files already downloaded are skipped (course files don't change on the server).
    An interrupted download's .part file is resumed when the server supports ranges
    and the size is known; failures leave the .part for the next run.
    desc:    show a per-file byte progress bar with this label.
    counted: this file's size was already included in the overall estimate (pre-scan).
    """
    from . import progress, throttle

    limiter = limiter or throttle.files
    if not overwrite and have_file(dest, expected_size):
        if counted and expected_size:
            progress.expect(-expected_size)  # nothing to download after all
        return True
    if dest.exists() and not overwrite:
        log.debug("    incomplete earlier download, fetching again: %s", dest.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    for attempt in range(4):
        have = part.stat().st_size if part.exists() else 0
        if have and not (expected_size and have < int(expected_size)):
            part.unlink(missing_ok=True)  # can't verify a resume without the final size
            have = 0
        req_headers = dict(headers or {})
        if have:
            req_headers["Range"] = f"bytes={have}-"
        try:
            with limiter.slot(), \
                    session.get(url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True) as r:
                throttle.observe(r, limiter)
                if r.status_code in (401, 403, 404):
                    log.warning("    ! %s for %s", r.status_code, dest.name)
                    return False
                if r.status_code == 416:  # range not satisfiable: start over
                    part.unlink(missing_ok=True)
                    continue
                r.raise_for_status()
                resume = have > 0 and r.status_code == 206
                length = int(r.headers.get("Content-Length") or 0) or None
                if not counted and length and attempt == 0:
                    progress.expect(length)
                elif counted and resume and attempt == 0:
                    progress.expect(-have)  # already on disk
                pbar = progress.byte_bar(desc, (length or 0) + (have if resume else 0) or None) if desc else None
                try:
                    with progress.downloading(), open(part, "ab" if resume else "wb") as f:
                        if pbar and resume:
                            pbar.update(have)
                        for chunk in r.iter_content(chunk_size=1 << 16):
                            progress.check_abort()
                            if chunk:
                                f.write(chunk)
                                progress.add_bytes(len(chunk))
                                if pbar:
                                    pbar.update(len(chunk))
                finally:
                    if pbar:
                        pbar.close()
            if expected_size and part.stat().st_size < int(expected_size):
                raise OSError(f"incomplete: {part.stat().st_size} of {expected_size} bytes")
            part.replace(dest)
            return True
        except (requests.RequestException, OSError) as e:
            wait = 2 ** attempt
            if isinstance(e, requests.RequestException):
                limiter.error()
            log.debug("    download error %s (attempt %d): %s", dest.name, attempt + 1, redact(str(e)))
            time.sleep(wait)
    log.warning("    ! failed to download %s (will retry next run)", dest.name)
    return False  # the .part file is kept so the next run can resume it


def human_size(n: Optional[int]) -> str:
    if not n:
        return ""
    f = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if f < 1024:
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{f:.1f} TB"


def fmt_date(s: Optional[str]) -> str:
    """Format an ISO8601 Canvas timestamp for display (local time)."""
    if not s:
        return ""
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return s
