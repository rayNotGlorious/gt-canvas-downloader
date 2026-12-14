"""Interactive browser login for Canvas and Gradescope (for when you can't create a Canvas token).

Opens a real Chromium window. You log in normally (GT SSO + Duo); once the program
detects a valid session it copies the cookies and closes the window. The browser
profile is kept in ~/.cache/canvas_downloader/browser, so later runs usually only
flash the window briefly because you are still logged in.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .utils import log

PROFILE_DIR = Path(os.environ.get("CANVAS_DL_PROFILE", Path.home() / ".cache" / "canvas_downloader" / "browser"))
TIMEOUT_S = 15 * 60


class LoginError(Exception):
    pass


def cookie_header(cookies: list[dict], host: str) -> str:
    """Cookies (Playwright format) that apply to `host`, as a Cookie header string."""
    out = {}
    for c in cookies:
        dom = c.get("domain", "").lstrip(".")
        if host == dom or host.endswith("." + dom):
            out[c["name"]] = c["value"]
    return "; ".join(f"{k}={v}" for k, v in out.items())


def _has_display() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def browser_login(canvas_url: Optional[str], gradescope_url: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Log in interactively. Returns (canvas_cookie_header, gradescope_cookie_header)."""
    if not _has_display():
        raise LoginError("No display available for the login window. Set CANVAS_COOKIE / GRADESCOPE_COOKIE "
                         "in .env instead (see README).")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise LoginError("Playwright is not installed: pip install playwright && python -m playwright install chromium") from e

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    canvas_cookie = gs_cookie = None
    with sync_playwright() as pw:
        try:
            ctx = pw.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, viewport=None,
                                                        args=["--window-size=1100,850"])
        except Exception as e:
            raise LoginError(f"Could not open the login browser ({e}). Run: python -m playwright install chromium") from e
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if canvas_url:
                log.info("\n→ Log in to Canvas in the browser window that just opened (GT SSO + Duo)…")
                page.goto(canvas_url + "/login", wait_until="domcontentloaded")
                _wait(ctx, lambda: _ok(ctx, canvas_url + "/api/v1/users/self"), "Canvas")
                canvas_cookie = cookie_header(ctx.cookies(), urlparse(canvas_url).hostname or "")
                log.info("  ✓ Canvas login detected")
            if gradescope_url:
                log.info("\n→ Log in to Gradescope in the browser window: click 'School Credentials' → "
                         "Georgia Institute of Technology. (Close the window to skip Gradescope.)")
                page.goto(gradescope_url + "/login", wait_until="domcontentloaded")
                try:
                    _wait(ctx, lambda: _gradescope_logged_in(ctx, gradescope_url), "Gradescope")
                    gs_cookie = cookie_header(ctx.cookies(), urlparse(gradescope_url).hostname or "")
                    log.info("  ✓ Gradescope login detected")
                except LoginError as e:
                    log.warning("  Gradescope login skipped: %s", e)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
    return canvas_cookie, gs_cookie


def _status(ctx, url: str, no_redirect: bool = False, accept: str = "application/json") -> int:
    try:
        r = ctx.request.get(url, max_redirects=0 if no_redirect else 20, timeout=15000, headers={"Accept": accept})
        return r.status
    except Exception as e:
        log.debug("    login check %s failed: %s", url, e)
        return 0


def _ok(ctx, url: str, no_redirect: bool = False) -> bool:
    return _status(ctx, url, no_redirect) == 200


def _gradescope_logged_in(ctx, gs_url: str) -> bool:
    # A browser tab already showing the dashboard or a course page means we're in.
    for pg in ctx.pages:
        u = urlparse(pg.url)
        if u.hostname and u.hostname.endswith("gradescope.com") and u.path.startswith(("/account", "/courses")):
            return True
    # Otherwise ask for the dashboard like a browser would (HTML, not JSON); logged-out users get a redirect.
    st = _status(ctx, gs_url + "/account", no_redirect=True, accept="text/html,application/xhtml+xml,*/*")
    log.debug("    gradescope /account -> %s", st)
    return st == 200


def _enter_pressed() -> bool:
    """True if the user pressed Enter in the terminal (manual 'I'm logged in')."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():
            if msvcrt.getwch() in ("\r", "\n"):
                return True
        return False
    try:
        import select

        if select.select([sys.stdin], [], [], 0)[0]:
            sys.stdin.readline()
            return True
    except (OSError, ValueError):  # select() on stdin isn't supported on Windows consoles
        pass
    return False


def _wait(ctx, check, name: str) -> None:
    start = time.time()
    next_hint = start + 20
    while time.time() - start < TIMEOUT_S:
        if not ctx.pages:
            raise LoginError(f"browser window was closed before {name} login finished")
        if check():
            return
        if _enter_pressed():
            log.info("  (continuing because Enter was pressed)")
            return
        if time.time() >= next_hint:
            log.info("  …still waiting for %s login. If you're already logged in, press Enter here.", name)
            next_hint = time.time() + 60
        try:
            ctx.pages[0].wait_for_timeout(2000)
        except Exception:
            time.sleep(2)
    raise LoginError(f"timed out waiting for {name} login")


# ------------------------------------------------------------ session cache
# The login cookies are kept between runs (like a browser's "stay signed in"), so a
# re-run doesn't need the login window until Canvas expires the session.
SESSION_FILE = PROFILE_DIR.parent / "session.json"


def load_session(canvas_url: str) -> tuple[Optional[str], Optional[str]]:
    import json

    try:
        d = json.loads(SESSION_FILE.read_text())
    except (OSError, ValueError):
        return None, None
    if d.get("canvas_url") != canvas_url:
        return None, None
    return d.get("canvas") or None, d.get("gradescope") or None


def save_session(canvas_url: str, canvas_cookie: Optional[str], gs_cookie: Optional[str]) -> None:
    import json

    try:
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(SESSION_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"canvas_url": canvas_url, "canvas": canvas_cookie or "", "gradescope": gs_cookie or "",
                       "saved": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
        os.chmod(SESSION_FILE, 0o600)
    except OSError as e:
        log.debug("could not save session: %s", e)


def clear_session() -> None:
    try:
        SESSION_FILE.unlink()
    except OSError:
        pass
