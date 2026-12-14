"""Recognise Canvas / Kaltura URLs embedded in course HTML."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

KALTURA_ID = r"\d_[a-z0-9]{8}"
_KALTURA_PATTERNS = [
    re.compile(rf"(?i)entry_?id(?:/|=|:)({KALTURA_ID})\b"),
    re.compile(rf"(?i)/media/(?:t/|[^/?#]+/)?({KALTURA_ID})\b"),
    re.compile(rf"(?i)/embedIframeJs/.*?entry_id/({KALTURA_ID})\b"),
    re.compile(rf"(?i)[?&]entry_?id=({KALTURA_ID})\b"),
]

_COURSE_OBJ = re.compile(
    r"/courses/(?P<cid>\d+)/(?P<kind>pages|wiki|assignments|discussion_topics|announcements|quizzes|modules|grades|files|syllabus)"
    r"(?:/(?P<ident>[^/?#]+))?(?:/(?P<rest>[^?#]*))?"
)
_FILE = re.compile(r"/(?:courses|users|groups)/\d+/files/(\d+)|^/files/(\d+)|/api/v1/files/(\d+)")
_MEDIA_OBJ = re.compile(r"/media_objects(?:_iframe)?/([A-Za-z0-9_]+)")
_MEDIA_ATTACH = re.compile(r"/media_attachments_iframe/(\d+)")


@dataclass(frozen=True)
class Link:
    kind: str  # file, page, assignment, discussion, quiz, module, module_item, syllabus, grades, kaltura, media_object, files_index
    ident: str = ""
    course_id: Optional[int] = None


def kaltura_entry(url: str) -> Optional[str]:
    u = unquote(unquote(url or ""))
    for pat in _KALTURA_PATTERNS:
        m = pat.search(u)
        if m:
            return m.group(1)
    return None


def is_kaltura_url(url: str) -> bool:
    u = unquote(unquote(url or "")).lower()
    return "kaltura" in u or "kaf." in u or "mediaspace" in u


def classify(url: str, canvas_host: str) -> Optional[Link]:
    """Classify a URL found in Canvas HTML. Returns None for unrelated links."""
    if not url or url.startswith(("#", "mailto:", "javascript:", "data:")):
        return None
    p = urlparse(url)
    host = p.netloc.lower()
    same_host = not host or host == canvas_host.lower()

    # Kaltura (either directly or via Canvas' external_tools/retrieve?url=…)
    if is_kaltura_url(url):
        eid = kaltura_entry(url)
        if eid:
            return Link("kaltura", eid)
    if not same_host:
        return None

    path = unquote(p.path)
    qs = parse_qs(p.query)

    m = _MEDIA_ATTACH.search(path)
    if m:
        return Link("file", m.group(1))
    m = _MEDIA_OBJ.search(path)
    if m:
        return Link("media_object", m.group(1))
    m = _FILE.search(path)
    if m:
        return Link("file", next(g for g in m.groups() if g))
    if path.rstrip("/").endswith("/files") and "preview" in qs:
        return Link("file", qs["preview"][0])

    m = _COURSE_OBJ.search(path)
    if not m:
        return None
    cid = int(m.group("cid"))
    kind, ident, rest = m.group("kind"), m.group("ident") or "", m.group("rest") or ""
    if kind in ("pages", "wiki"):
        return Link("page", ident, cid) if ident else Link("pages_index", "", cid)
    if kind == "assignments":
        if ident == "syllabus":
            return Link("syllabus", "", cid)
        return Link("assignment", ident, cid) if ident.isdigit() else Link("assignments_index", "", cid)
    if kind in ("discussion_topics", "announcements"):
        return Link("discussion", ident, cid) if ident.isdigit() else Link(f"{kind}_index", "", cid)
    if kind == "quizzes":
        return Link("quiz", ident, cid) if ident.isdigit() else Link("quizzes_index", "", cid)
    if kind == "modules":
        if ident == "items" and rest.split("/")[0].isdigit():
            return Link("module_item", rest.split("/")[0], cid)
        return Link("modules_index", ident, cid)
    if kind == "grades":
        return Link("grades", "", cid)
    if kind == "syllabus":
        return Link("syllabus", "", cid)
    if kind == "files":
        return Link("files_index", "", cid)
    return None
