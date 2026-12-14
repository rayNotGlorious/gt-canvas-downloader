"""Thin Canvas REST API client with pagination, rate-limit handling and soft failures."""
from __future__ import annotations

import json
import time
from typing import Any, Iterator, Optional

import requests
from urllib.parse import urlparse

from . import progress, throttle
from .utils import log, make_session


class CanvasError(Exception):
    pass


class Canvas:
    def __init__(self, base_url: str, token: str = "", cookie: str = ""):
        """Authenticate with an access token, or with a browser session Cookie header."""
        if not token and not cookie:
            raise CanvasError("No Canvas credentials: set CANVAS_TOKEN or CANVAS_COOKIE, or use the browser login.")
        self.base = base_url.rstrip("/")
        self.api = self.base + "/api/v1"
        self.session = make_session()
        self.session.headers["Accept"] = "application/json"
        self.cookie_auth = not token
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        else:
            host = urlparse(self.base).hostname or ""
            for part in cookie.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    self.session.cookies.set(k, v, domain=host)

    @staticmethod
    def parse(r: requests.Response) -> Any:
        """JSON body; Canvas prefixes cookie-session responses with 'while(1);'."""
        text = r.text
        if text.startswith("while(1);"):
            text = text[len("while(1);"):]
        try:
            return json.loads(text)
        except ValueError:
            return None

    # ------------------------------------------------------------------ core
    def _request(self, url: str, params: Any = None) -> Optional[requests.Response]:
        if not url.startswith("http"):
            url = self.api + "/" + url.lstrip("/")
        attempt = throttled = 0
        while attempt < 8 and throttled < 60:
            progress.check_abort()
            try:
                with throttle.api.slot():
                    r = self.session.get(url, params=params, timeout=60)
                    # Feeds the adaptive limiter: 403 "Rate Limit Exceeded", 429, X-Rate-Limit-Remaining…
                    throttle.observe(r, throttle.api)
            except requests.RequestException as e:
                log.debug("request error %s: %s", url, e)
                throttle.api.error()
                time.sleep(min(2 ** attempt, 30))
                attempt += 1
                continue
            if r.status_code in (429, 503) or (r.status_code == 403 and "rate limit" in r.text.lower()):
                throttled += 1  # not an error: the limiter has paused new API requests; retry after it
                continue
            if r.status_code == 401:
                body = r.text.lower()
                if "invalid access token" in body:
                    raise CanvasError("Canvas rejected the access token (401). Check CANVAS_TOKEN.")
                if "unauthenticated" in body or "authorization required" in body:
                    raise CanvasError("Canvas session expired or is not logged in. Run again to log in "
                                      "(already-downloaded files are kept).")
                return None  # 401 is also used for "user not authorized" on a resource
            if r.status_code in (403, 404, 400, 422):
                log.debug("  %s %s", r.status_code, url)
                return None
            if r.status_code >= 500:
                time.sleep(min(2 ** attempt, 30))
                attempt += 1
                continue
            return r
        log.warning("  ! giving up on %s", url)
        return None

    def get(self, path: str, params: Any = None) -> Any:
        r = self._request(path, params)
        return None if r is None else self.parse(r)

    def paginate(self, path: str, params: Any = None) -> Iterator[dict]:
        params = dict(params or {}) if not isinstance(params, list) else list(params)
        if isinstance(params, dict):
            params.setdefault("per_page", 100)
        else:
            params.append(("per_page", 100))
        url: Optional[str] = path
        first = True
        while url:
            r = self._request(url, params if first else None)
            first = False
            if r is None:
                return
            data = self.parse(r)
            if data is None:
                return
            if isinstance(data, dict):
                # A few endpoints wrap lists, e.g. {"quiz_submissions": [...]}
                lists = [v for v in data.values() if isinstance(v, list)]
                data = lists[0] if lists else [data]
            yield from data
            url = r.links.get("next", {}).get("url")

    def list(self, path: str, params: Any = None) -> list[dict]:
        return list(self.paginate(path, params))

    # --------------------------------------------------------------- helpers
    def me(self) -> dict:
        me = self.get("users/self")
        if not me:
            raise CanvasError("Could not fetch /users/self – is CANVAS_URL/CANVAS_TOKEN correct?")
        return me

    def all_courses(self) -> list[dict]:
        """Every course the user is/was enrolled in – current, past, and future."""
        include = [("include[]", i) for i in ("term", "total_scores", "teachers", "course_image", "syllabus_body", "tabs")]
        seen: dict[int, dict] = {}
        queries = [
            [],
            [("enrollment_state", "active")],
            [("enrollment_state", "completed")],
            [("enrollment_state", "invited_or_pending")],
            [("state[]", "available"), ("state[]", "completed")],
        ]
        for q in queries:
            for c in self.paginate("courses", include + q):
                if c.get("id") and c["id"] not in seen:
                    seen[c["id"]] = c
        return list(seen.values())

    def file(self, file_id: int | str, course_id: Optional[int] = None) -> Optional[dict]:
        """File metadata. Course-scoped lookup works even when the Files tab is hidden."""
        if course_id:
            f = self.get(f"courses/{course_id}/files/{file_id}", {"include[]": "usage_rights"})
            if f and f.get("url") is not None:
                return f
        f = self.get(f"files/{file_id}")
        return f if f and f.get("id") else None
