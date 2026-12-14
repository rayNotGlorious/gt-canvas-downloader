"""Kaltura (Canvas "Media Gallery" tab and embedded Kaltura videos).

Georgia Tech's Media Gallery is Kaltura KAF, launched from Canvas over LTI.
Flow:
  1. Start the LTI launch of the Media Gallery tool (or of an embedded KAF video):
     - browser-session login: load the Canvas tool page itself, exactly like the
       browser does (Canvas refuses the sessionless-launch API for cookie sessions);
     - access token: ask the API for a *sessionless launch* URL.
  2. Follow the LTI auto-submit form chain (LTI 1.1 or 1.3) with a requests session;
     this lands us inside KAF with a Kaltura Session (KS) embedded in the page.
     For plain player embeds (cdnapisec.kaltura.com/...embedIframeJs) without a KAF
     session, an anonymous *widget* session is used, like the web player does.
  3. Use the Kaltura API (media.list / flavorAsset / captionAsset) with that KS to
     enumerate and download media. Falls back to scraping + playManifest + HLS.
"""
from __future__ import annotations

import html as htmllib
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .canvas_api import Canvas
from . import progress, throttle
from .links import KALTURA_ID
from .utils import glob_escape, log, make_session, redact, safe_name, write_text

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
KS_RE = [
    re.compile(r'["\']ks["\']\s*:\s*["\']([A-Za-z0-9+/=_\-|]{40,})["\']'),
    re.compile(r'\bks\s*[:=]\s*["\']([A-Za-z0-9+/=_\-|]{40,})["\']'),
    re.compile(r"/ks/([A-Za-z0-9+/=_\-|]{40,})"),
    re.compile(r"[?&](?:amp;)?ks=([A-Za-z0-9+/=_\-|%]{40,})"),
]
PID_RE = [
    re.compile(r'partner_?id["\']?\s*[:=]\s*["\']?(\d{3,})', re.I),
    re.compile(r"/p/(\d{3,})/"),
    re.compile(r"/partner_id/(\d{3,})"),
]
SERVICE_RE = re.compile(r'["\']service_?url["\']\s*:\s*["\'](https?:[^"\']+)["\']', re.I)
CATEGORY_RE = [
    # (lookbehind: not "rootGalleryCategoryId", which is the parent of every course gallery)
    re.compile(r'(?<![A-Za-z])category_?id["\']?\s*[:=]\s*["\']?(\d{3,})', re.I),
    re.compile(r'data-category-?id=["\'](\d+)', re.I),
    re.compile(r"/categoryid/(\d+)", re.I),
    re.compile(r'(?<![A-Za-z])channel_?id["\']?\s*[:=]\s*["\']?(\d{3,})', re.I),
]
CHANNEL_RE = re.compile(r"/channel(?:\\?/)[^/\\\"'?#]+(?:\\?/)(\d{3,})")  # KAF course gallery: /channel/<name>/<categoryId>
ENTRY_RE = re.compile(rf"(?<![a-z0-9_])({KALTURA_ID})(?![a-z0-9_])")
JS_REDIRECT = re.compile(r"""(?:window|document|top)\.location(?:\.href)?\s*=\s*["']([^"']+)["']""")
META_REFRESH = re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+url=([^"'>]+)""", re.I)


class KalturaSession:
    def __init__(self, canvas: Canvas, course_id: int, debug_dir: Optional[Path] = None):
        self.canvas = canvas
        self.course_id = course_id
        self.http = make_session(BROWSER_UA)
        self.ks: Optional[str] = None
        self.ks_pool: list[str] = []  # every KS seen; pages often carry several with different privileges
        self.partner_id: Optional[str] = None
        self.service_url = "https://www.kaltura.com"
        self.kaf_base: Optional[str] = None
        self.category_ids: set[str] = set()
        self.channel_category: Optional[str] = None  # the course gallery's category (most reliable)
        self.lti_context: dict[str, str] = {}
        self.pages: list[tuple[str, str]] = []  # (url, html) seen inside KAF
        self.debug_dir = debug_dir
        self.widget_ks = False
        self._ks_lock = threading.Lock()
        self.info: dict[str, dict] = {}  # entry id -> what to remember for the next run

    # ------------------------------------------------------------ LTI launch
    def launch(self, tool_id: Optional[str] = None, url: Optional[str] = None) -> Optional[requests.Response]:
        """LTI-launch the tool. Returns the final response if we ended up inside Kaltura."""
        methods = [self._launch_via_page, self._launch_sessionless] if self.canvas.cookie_auth \
            else [self._launch_sessionless]
        saved = (self.ks, self.widget_ks)
        if self.widget_ks:  # let the launch pick up a real (user) KS instead
            self.ks, self.widget_ks = None, False
        for m in methods:
            try:
                r = m(tool_id, url)
            except requests.RequestException as e:
                log.debug("    LTI launch (%s) failed: %s", m.__name__, e)
                continue
            if r is not None:
                self._harvest(r)
                if self.kaf_base or self.ks:
                    if not self.ks and saved[1]:
                        self.ks, self.widget_ks = saved
                    return r
        if not self.ks:
            self.ks, self.widget_ks = saved
        log.debug("    Kaltura launch failed (%s)", {"id": tool_id} if tool_id else {"url": (url or "")[:120]})
        self._save_debug("launch")
        return None

    def _launch_sessionless(self, tool_id: Optional[str], url: Optional[str]) -> Optional[requests.Response]:
        params = {"id": tool_id} if tool_id else {"url": url}
        data = self.canvas.get(f"courses/{self.course_id}/external_tools/sessionless_launch", params)
        if not data or not data.get("url"):
            log.debug("    sessionless launch unavailable (%s)", {k: str(v)[:120] for k, v in params.items()})
            return None
        return self._follow(self.http.get(data["url"], timeout=60))

    def _launch_via_page(self, tool_id: Optional[str], url: Optional[str]) -> Optional[requests.Response]:
        """Open the Canvas page that hosts the tool (needs the browser session cookies)."""
        self.http.cookies.update(self.canvas.session.cookies)  # domain-scoped to the Canvas host
        base = f"{self.canvas.base}/courses/{self.course_id}/external_tools"
        if tool_id:
            page, params = f"{base}/{tool_id}", {"display": "borderless"}
        else:
            page, params = f"{base}/retrieve", {"display": "borderless", "url": url}
        r = self.http.get(page, params=params, timeout=60, headers={"Accept": "text/html,application/xhtml+xml"})
        if r.status_code != 200:
            log.debug("    tool page %s -> %s", r.url[:120], r.status_code)
        return self._follow(r)

    @staticmethod
    def is_lti_url(url: str) -> bool:
        """True for KAF / LTI launch URLs (as opposed to plain Kaltura player embeds)."""
        u = url.lower()
        if "embediframejs" in u or "/embedplaykitjs/" in u or "/p/" in urlparse(u).path[:4]:
            return False
        host = urlparse(u).netloc
        return "kaf.kaltura.com" in host or "browseandembed" in u or "external_tools" in u or "/lti" in u

    def note_embed_url(self, url: str) -> None:
        """Learn the partner id from an embedded player URL."""
        if not url or self.partner_id:
            return
        for pat in PID_RE:
            m = pat.search(url)
            if m:
                self.partner_id = m.group(1)
                return

    def _save_debug(self, prefix: str) -> None:
        if not self.debug_dir or not self.pages:
            return
        for i, (u, h) in enumerate(self.pages[-8:]):
            write_text(self.debug_dir / f"{prefix}_page_{i}.html", f"<!-- {u} -->\n{h}")

    def _follow(self, r: requests.Response, hops: int = 12) -> requests.Response:
        for _ in range(hops):
            text = r.text if "html" in r.headers.get("Content-Type", "") else ""
            if not text:
                break
            self.pages.append((r.url, text))
            self._harvest(r)
            soup = BeautifulSoup(text, "html.parser")
            form = self._auto_form(soup)
            if form is not None:
                data = {i["name"]: i.get("value", "") for i in form.find_all(["input", "textarea"]) if i.get("name")}
                for k in ("context_id", "custom_canvas_course_id", "context_title", "resource_link_id"):
                    if k in data:
                        self.lti_context[k] = data[k]
                action = urljoin(r.url, htmllib.unescape(form.get("action") or r.url))
                if (form.get("method") or "get").lower() == "post":
                    r = self.http.post(action, data=data, timeout=60)
                else:
                    r = self.http.get(action, params=data, timeout=60)
                continue
            m = JS_REDIRECT.search(text) or META_REFRESH.search(text)
            if m and len(text) < 40000:
                # JS string literals often escape slashes: "\/channel\/123\/456"
                nxt = urljoin(r.url, htmllib.unescape(m.group(1)).replace("\\/", "/"))
                if nxt != r.url:
                    r = self.http.get(nxt, timeout=60)
                    continue
            break
        return r

    @staticmethod
    def _auto_form(soup: BeautifulSoup):
        for form in soup.find_all("form"):
            if not form.get("action"):
                continue
            fid = (form.get("id") or "") + " " + " ".join(form.get("class") or [])
            visible = [i for i in form.find_all("input") if (i.get("type") or "text").lower() in ("text", "password", "email")]
            known = re.search(r"tool_form|lti|launch|oidc|redirect", fid, re.I)
            lti_fields = form.find(attrs={"name": re.compile(r"^(id_token|lti_message_type|oauth_signature|login_hint|state|SAMLResponse)$")})
            if (known or lti_fields) and not visible:
                return form
        return None

    def _harvest(self, r: requests.Response) -> None:
        text = r.text if r is not None else ""
        host = urlparse(r.url).netloc
        if "kaltura" in host or "mediaspace" in host:
            self.kaf_base = f"{urlparse(r.url).scheme}://{host}"
        for pat in KS_RE:
            for m in pat.finditer(text):
                k = requests.utils.unquote(m.group(1))
                if k not in self.ks_pool:
                    self.ks_pool.append(k)
        if not self.ks and self.ks_pool:
            self.ks = self.ks_pool[0]
        if not self.partner_id:
            for pat in PID_RE:
                m = pat.search(text)
                if m:
                    self.partner_id = m.group(1)
                    break
        m = SERVICE_RE.search(text)
        if m:
            self.service_url = m.group(1).replace("\\/", "/").rstrip("/")
        for pat in CATEGORY_RE:
            self.category_ids.update(pat.findall(text))
        m = CHANNEL_RE.search(r.url) or CHANNEL_RE.search(text)
        if m:
            self.channel_category = m.group(1)

    def ensure_ks(self, entry_id: Optional[str] = None) -> bool:
        """Get a KS: from a KAF entry page if we're inside KAF, else an anonymous widget session."""
        with self._ks_lock:
            if self.ks:
                return True
            if self.kaf_base and entry_id:
                for p in (f"/browseandembed/index/media/entryid/{entry_id}", f"/media/t/{entry_id}"):
                    try:
                        r = self._follow(self.http.get(self.kaf_base + p, timeout=60))
                        self._harvest(r)
                    except requests.RequestException:
                        continue
                    if self.ks:
                        return True
            if self.partner_id:
                res = self.api("session", "startWidgetSession", widgetId=f"_{self.partner_id}")
                if isinstance(res, dict) and res.get("ks"):
                    self.ks, self.widget_ks = res["ks"], True
                    log.debug("    using a Kaltura widget session (partner %s)", self.partner_id)
            return bool(self.ks)

    # ----------------------------------------------------------- Kaltura API
    def api(self, service: str, action: str, **params: Any) -> Any:
        """Call the Kaltura API. If the KS is rejected, retry with the other KSs the pages carried."""
        tried: list[Optional[str]] = []
        ks = self.ks
        while True:
            tried.append(ks)
            j = self._api_once(service, action, ks, dict(params))
            if not (isinstance(j, dict) and j.get("objectType") == "KalturaAPIException"):
                if ks != self.ks and ks:
                    log.debug("    switching to another Kaltura session (KS #%d)", self.ks_pool.index(ks) + 1)
                    self.ks = ks
                return j
            msg = str(j.get("message") or "")
            log.debug("    kaltura api %s.%s: %s", service, action, msg)
            ks_problem = re.search(r"\bks\b|actions limit|privilege|forbidden|expired", msg, re.I)
            nxt = next((k for k in self.ks_pool if k not in tried), None) if ks_problem else None
            if not nxt:
                return None
            ks = nxt

    def _api_once(self, service: str, action: str, ks: Optional[str], params: dict) -> Any:
        if ks:
            params["ks"] = ks
        params["format"] = 1
        if self.partner_id and "ks" not in params:
            params["partnerId"] = self.partner_id
        try:
            r = self.http.post(f"{self.service_url}/api_v3/service/{service}/action/{action}", data=params, timeout=60)
            return r.json()
        except (requests.RequestException, ValueError) as e:
            log.debug("    kaltura api %s.%s failed: %s", service, action, e)
            return None

    def _list_all(self, service: str, filt: dict) -> list[dict]:
        out: list[dict] = []
        for page in range(1, 50):
            params = {f"filter:{k}": v for k, v in filt.items()}
            params.update({"pager:pageSize": 500, "pager:pageIndex": page})
            res = self.api(service, "list", **params)
            objs = (res or {}).get("objects") or []
            out.extend(objs)
            if len(objs) < 500:
                break
        return out

    # --------------------------------------------------------- media gallery
    def gallery_entries(self) -> list[dict]:
        """Entries in the course Media Gallery: list of dicts with at least 'id'."""
        entries: dict[str, dict] = {}
        # 1. Kaltura API by category discovered in the gallery page.
        cats = {self.channel_category} if self.channel_category else set(self.category_ids)
        ctx = self.lti_context.get("context_id")
        if self.ks and ctx and not self.channel_category:
            for filt in ({"nameOrReferenceIdStartsWith": ctx}, {"freeText": ctx}):
                for c in self._list_all("category", filt):
                    cats.add(str(c.get("id")))
        if self.ks:
            for cid in cats:
                for e in self._list_all("media", {"objectType": "KalturaMediaEntryFilter", "categoryAncestorIdIn": cid, "statusIn": "2"}):
                    entries.setdefault(e["id"], e)
        # 2. The entry list KAF embeds as JSON in the gallery page ("entries":[{...}]).
        #    (GT's page KSs can't list the category, but they can read each entry.)
        if not entries:
            for e in self._page_entries():
                entries.setdefault(e["id"], e)
            for e in self._search_channel_entries():  # galleries bigger than the first page
                entries.setdefault(e["id"], e)
        # 3. Scrape entry ids from links in the KAF pages (and follow simple pagination).
        if not entries:
            for eid in self._scrape_gallery():
                entries.setdefault(eid, {"id": eid})
        if not entries:
            self._save_debug("gallery")
        elif self.channel_category:
            cat = self.api("category", "get", id=self.channel_category)
            expected = int((cat or {}).get("entriesCount") or 0)
            if expected > len(entries):
                # The count includes entries the instructor hasn't published to students;
                # KAF's own search (what you see in the browser) returns the same visible set.
                log.info("  media gallery: %d of %d entries are visible to students (the rest are hidden/unpublished)",
                         len(entries), expected)
        return list(entries.values())

    def _search_channel_entries(self, max_pages: int = 200) -> list[dict]:
        """Page through KAF's channel search (/esearch/search-channel), which the gallery uses."""
        if not (self.kaf_base and self.channel_category):
            return []
        found: dict[str, dict] = {}
        for page in range(1, max_pages + 1):
            try:
                r = self.http.get(self.kaf_base + "/esearch/search-channel", timeout=60,
                                  params={"categoryId": self.channel_category, "page": page, "format": "ajax"},
                                  headers={"X-Requested-With": "XMLHttpRequest"})
                data = r.json() if r.ok else {}
            except (requests.RequestException, ValueError):
                break
            html_parts = [c.get("content") for c in (data.get("content") or []) if isinstance(c, dict)] \
                if isinstance(data, dict) else []
            new = 0
            for part in html_parts:
                if not isinstance(part, str):
                    continue
                # Results are React props inside a script; take entry objects, else bare entry ids.
                hits = self._entries_in(part) or [{"id": i} for i in dict.fromkeys(
                    re.findall(rf'"id"\s*:\s*"({KALTURA_ID})"', part.replace('\\"', '"')))]
                for e in hits:
                    if e["id"] not in found:
                        found[e["id"]] = e
                        new += 1
            if not new:
                break
        return list(found.values())

    def _page_entries(self) -> list[dict]:
        """Entries from JSON "entries": [...] arrays embedded in KAF pages."""
        out: dict[str, dict] = {}
        for url, text in self.pages:
            if self.kaf_base and url.startswith(self.kaf_base):
                for e in self._entries_in(text):
                    out.setdefault(e["id"], e)
        return list(out.values())

    @staticmethod
    def _entries_in(text: str) -> list[dict]:
        """Entry objects from JSON "entries": [...] arrays inside a page or script."""
        dec = json.JSONDecoder()
        out: list[dict] = []
        for m in re.finditer(r'"entries"\s*:\s*\[', text):
            try:
                arr, _ = dec.raw_decode(text, m.end() - 1)
            except ValueError:
                continue
            for e in arr if isinstance(arr, list) else []:
                if isinstance(e, dict) and re.fullmatch(KALTURA_ID, str(e.get("id") or "")):
                    out.append({k: e[k] for k in ("id", "name", "description", "mediaType", "duration", "thumbnailUrl",
                                                  "tags", "createdAt", "updatedAt") if e.get(k) not in (None, "")})
        return out

    def _scrape_gallery(self) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()

        def collect(text: str) -> int:
            soup = BeautifulSoup(text, "html.parser")
            new = 0
            hay = " ".join(
                [a.get("href", "") for a in soup.find_all("a")]
                + [str(t.get("data-entryid", "")) for t in soup.find_all(attrs={"data-entryid": True})]
                + [img.get("src", "") for img in soup.find_all("img")]
            )
            for eid in ENTRY_RE.findall(hay):
                if eid not in seen:
                    seen.add(eid)
                    found.append(eid)
                    new += 1
            return new

        kaf_pages = [(u, h) for u, h in self.pages if self.kaf_base and u.startswith(self.kaf_base)]
        for _, h in kaf_pages:
            collect(h)
        if not kaf_pages:
            return found
        base_url, base_html = kaf_pages[-1]
        # Pagination: explicit "page/2" style links, else guess common KAF patterns.
        m = re.search(r'href=["\']([^"\']*?(?:/page/|[?&]page=)2[^"\']*)["\']', base_html)
        templates = []
        if m:
            t = htmllib.unescape(m.group(1))
            templates.append(urljoin(base_url, re.sub(r"(/page/|page=)2", r"\g<1>{n}", t)))
        templates += [base_url.rstrip("/") + "/page/{n}", base_url + ("&" if "?" in base_url else "?") + "page={n}"]
        for tpl in templates:
            got_any = False
            for n in range(2, 100):
                try:
                    r = self.http.get(tpl.format(n=n), timeout=60)
                except requests.RequestException:
                    break
                if r.status_code != 200 or collect(r.text) == 0:
                    break
                got_any = True
            if got_any:
                break
        return found

    # -------------------------------------------------------------- download
    def entry_meta(self, entry_id: str) -> dict:
        self.ensure_ks(entry_id)
        meta = self.api("baseEntry", "get", entryId=entry_id)
        if not meta:
            res = self.api("baseEntry", "list", **{"filter:idEqual": entry_id})
            objs = (res or {}).get("objects") or []
            meta = objs[0] if objs else None
        return meta or {"id": entry_id}

    def download_entry(self, entry_id: str, dest_dir: Path, meta: Optional[dict] = None,
                       prev: Optional[dict] = None) -> Optional[Path]:
        """Download the best available rendition of an entry. Returns the local path.

        A file downloaded by an earlier run is kept as is (no requests are made).
        After the call, self.info[entry_id] holds what should be recorded for next time.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        existing = [p for p in dest_dir.glob(f"*[[]{entry_id}[]].*")
                    if p.suffix not in (".vtt", ".srt", ".xml", ".jpg") and not p.name.endswith((".part", ".key"))]
        if existing:
            self.info[entry_id] = {"name": (meta or {}).get("name") or (prev or {}).get("name")}
            return existing[0]
        self.ensure_ks(entry_id)
        if not (meta and meta.get("objectType")):  # page JSON is partial; the API object has type/source info
            meta = {**(meta or {}), **{k: v for k, v in self.entry_meta(entry_id).items() if v not in (None, "")}}
        info: dict[str, Any] = {"name": meta.get("name"), "updatedAt": meta.get("updatedAt")}
        self.info[entry_id] = info
        name = safe_name(meta.get("name") or entry_id, 80)
        if str(meta.get("createdAt") or "").isdigit():  # recording date first: gallery names are often identical
            name = time.strftime("%Y-%m-%d ", time.localtime(int(meta["createdAt"]))) + name
        media_type = int(meta.get("mediaType") or 1)  # 1 video, 2 image, 5 audio
        pid = self.partner_id or str(meta.get("partnerId") or "")

        # External media: the gallery entry only points at YouTube.
        if "externalmedia" in str(meta.get("type") or "").lower() or meta.get("externalSourceType"):
            info["source"] = f"{meta.get('externalSourceType') or 'external'}:{meta.get('referenceId')}"
            if str(meta.get("externalSourceType") or "").lower() == "youtube" and meta.get("referenceId"):
                got = youtube_download(str(meta["referenceId"]), dest_dir / f"{name} [{entry_id}]")
                if got:
                    return got
                info["error"] = "YouTube download failed" + ("" if have_ytdlp() else " (yt-dlp is not installed)")
            else:
                info["error"] = f"external media ({meta.get('externalSourceType') or 'unknown source'})"
            info["url"] = f"https://www.youtube.com/watch?v={meta.get('referenceId')}" if meta.get("referenceId") else ""
            log.warning("    ! could not download %s (%s): %s", entry_id, meta.get("name", ""), info["error"])
            return None

        flavors = [f for f in self._list_all("flavorAsset", {"entryIdEqual": entry_id}) if f.get("status") == 2] if self.ks else []

        def score(f: dict) -> tuple:
            ext = (f.get("fileExt") or "").lower()
            web = ext in ("mp4", "m4v", "mp3", "m4a", "webm")
            return (web, f.get("isOriginal") and web, f.get("height") or 0, f.get("bitrate") or 0)

        flavors.sort(key=score, reverse=True)

        candidates: list[tuple[str, str, str]] = []  # (url, ext, resume key)
        if media_type == 2:
            if meta.get("downloadUrl"):
                candidates.append((meta["downloadUrl"], ".jpg", "img"))
            if meta.get("thumbnailUrl"):
                candidates.append((meta["thumbnailUrl"] + "/width/0/height/0", ".jpg", "thumb"))
        for f in flavors[:3]:
            u = self.api("flavorAsset", "getUrl", id=f["id"])
            if isinstance(u, str) and u.startswith("http"):
                candidates.append((u, "." + (f.get("fileExt") or "mp4").lower(), f"{f['id']}:{f.get('version')}"))
        if pid:
            base = f"https://cdnapisec.kaltura.com/p/{pid}/sp/{pid}00/playManifest/entryId/{entry_id}"
            ks = f"/ks/{self.ks}" if self.ks else ""
            ext = ".mp3" if media_type == 5 else ".mp4"
            candidates.append((f"{base}/format/download/protocol/https/flavorParamIds/0{ks}/a{ext}", ext, "pm-download"))
            candidates.append((f"{base}/format/url/protocol/https{ks}/a{ext}", ext, "pm-url"))
        for url, ext, key in candidates:
            dest = dest_dir / f"{name} [{entry_id}]{ext}"
            if self._fetch_media(url, dest, key):
                self._captions(entry_id, dest)
                return dest
        # Last resort: HLS via ffmpeg.
        if pid and media_type != 2 and shutil.which("ffmpeg"):
            ks = f"/ks/{self.ks}" if self.ks else ""
            m3u8 = f"https://cdnapisec.kaltura.com/p/{pid}/sp/{pid}00/playManifest/entryId/{entry_id}/format/applehttp/protocol/https{ks}/a.m3u8"
            dest = dest_dir / f"{name} [{entry_id}].mp4"
            if self._ffmpeg(m3u8, dest, duration=meta.get("duration")):
                self._captions(entry_id, dest)
                return dest
        info["error"] = "no downloadable rendition" if not flavors else "download failed"
        log.warning("    ! could not download Kaltura entry %s (%s)", entry_id, meta.get("name", ""))
        return None

    def _fetch_media(self, url: str, dest: Path, key: str = "") -> bool:
        """Stream to <dest>.part; resumes a .part left by an interrupted run (same rendition)."""
        part = dest.with_name(dest.name + ".part")
        keyfile = dest.with_name(dest.name + ".part.key")
        have = part.stat().st_size if part.exists() else 0
        if have and (not key or not keyfile.exists() or keyfile.read_text() != key):
            part.unlink(missing_ok=True)
            have = 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with throttle.video.slot(), self.http.get(url, stream=True, timeout=120, allow_redirects=True, headers=headers) as r:
                throttle.observe(r, throttle.video)
                ctype = r.headers.get("Content-Type", "")
                if r.status_code not in (200, 206) or ctype.startswith(("text/", "application/json", "application/xml")):
                    return False
                if "mpegurl" in ctype.lower():
                    return False
                resume = r.status_code == 206 and have > 0
                if have and not resume:
                    have = 0  # server ignored the range: start over
                length = int(r.headers.get("Content-Length") or 0) or None
                total = (length + have) if length else None
                if length:
                    progress.expect(length)
                if key:
                    keyfile.write_text(key)
                if resume:
                    log.debug("    resuming %s at %s", dest.name, progress.fmt_bytes(have))
                with progress.byte_bar(dest.name, total) as pbar, progress.downloading(), \
                        open(part, "ab" if resume else "wb") as f:
                    pbar.update(have)
                    for chunk in r.iter_content(1 << 16):
                        progress.check_abort()
                        f.write(chunk)
                        progress.add_bytes(len(chunk))
                        pbar.update(len(chunk))
            size = part.stat().st_size
            if (total and size < total) or size < 4096:
                if size < 4096:
                    part.unlink(missing_ok=True)
                return False  # incomplete: the .part is kept and resumed next time
            part.replace(dest)
            keyfile.unlink(missing_ok=True)
            return True
        except (requests.RequestException, OSError) as e:
            if isinstance(e, requests.RequestException):
                throttle.video.error()
            log.debug("    media fetch failed %s: %s", redact(url[:160]), e)
            return False  # keep the .part for resuming

    @staticmethod
    def _ffmpeg(m3u8: str, dest: Path, duration: Any = None) -> bool:
        """Download an HLS stream. Shows progress in seconds of video (bytes aren't known ahead)."""
        part = dest.with_name(dest.stem + ".part.mp4")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-i", m3u8,
               "-c", "copy", "-bsf:a", "aac_adtstoasc", str(part)]
        total = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
        last_size = 0
        try:
            with throttle.video.slot(), \
                    progress.bar("    " + dest.name[:34] + " (stream)", total=total, unit="s") as pbar, \
                    progress.downloading():
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for line in proc.stdout:  # key=value lines from -progress
                    key, _, val = line.strip().partition("=")
                    if key == "out_time_us" and val.isdigit():
                        pbar.n = min(int(val) / 1e6, total or float("inf"))
                        pbar.refresh()
                    elif key == "total_size" and val.isdigit():
                        progress.add_bytes(max(int(val) - last_size, 0))
                        last_size = int(val)
                stderr = proc.stderr.read()
                proc.wait(timeout=60)
        except (subprocess.SubprocessError, OSError):
            return False
        if proc.returncode == 0 and part.exists() and part.stat().st_size > 4096:
            part.replace(dest)
            return True
        part.unlink(missing_ok=True)
        log.debug("    ffmpeg failed: %s", redact(stderr[-500:]))
        return False

    def _captions(self, entry_id: str, video: Path) -> None:
        if not self.ks:
            return
        for cap in self._list_all("caption_captionAsset", {"entryIdEqual": entry_id}):
            url = self.api("caption_captionAsset", "getUrl", id=cap["id"])
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            try:
                r = self.http.get(url, timeout=60)
                r.raise_for_status()
            except requests.RequestException:
                continue
            label = safe_name(cap.get("label") or cap.get("language") or "captions", 40)
            text = r.content.decode("utf-8", "replace")
            if not text.lstrip().startswith("WEBVTT"):
                if "-->" not in text:
                    # DFXP/XML captions: keep the original file only.
                    write_text(video.with_name(f"{video.stem}.{label}.xml"), text)
                    continue
                text = "WEBVTT\n\n" + re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", text)
            write_text(video.with_name(f"{video.stem}.{label}.vtt"), text)


def find_media_gallery_tool(canvas: Canvas, course: dict) -> Optional[str]:
    """Return the external tool id behind the course's 'Media Gallery' tab."""
    tabs = course.get("tabs") or canvas.list(f"courses/{course['id']}/tabs") or []
    for t in tabs:
        label = (t.get("label") or "").lower()
        tid = str(t.get("id") or "")
        if tid.startswith("context_external_tool_") and ("media gallery" in label or "kaltura" in label):
            return tid.rsplit("_", 1)[-1]
    return None


# ---------------------------------------------------------------- YouTube
def have_ytdlp() -> bool:
    import importlib.util

    return importlib.util.find_spec("yt_dlp") is not None


def youtube_download(video_id: str, stem: Path) -> Optional[Path]:
    """Download a YouTube video (gallery entries that only link to YouTube) as MP4 + captions."""
    if not have_ytdlp():
        return None
    import yt_dlp

    class _Quiet:
        def debug(self, msg): pass
        def info(self, msg): pass
        def warning(self, msg): log.debug("    yt-dlp: %s", msg)
        def error(self, msg): log.debug("    yt-dlp: %s", msg)

    ffmpeg = shutil.which("ffmpeg")
    opts = {
        # MP4 (H.264 + AAC) plays everywhere; merging needs ffmpeg, else take the best single file.
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b" if ffmpeg else "b[ext=mp4]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(stem) + ".%(ext)s",
        "writesubtitles": True, "writeautomaticsub": False, "subtitleslangs": ["en.*", "en"], "subtitlesformat": "vtt",
        "noprogress": True, "quiet": True, "no_warnings": True, "logger": _Quiet(),
        "retries": 5, "continuedl": True, "noplaylist": True,
    }
    try:
        with throttle.video.slot(), progress.downloading(), yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    except Exception as e:  # yt-dlp raises many types
        log.debug("    yt-dlp failed for %s: %s", video_id, e)
        return None
    out = [p for p in stem.parent.glob(glob_escape(stem.name) + ".*")
           if p.suffix.lower() in (".mp4", ".webm", ".mkv", ".m4a") and ".part" not in p.name]
    if out:
        progress.add_bytes(out[0].stat().st_size)
    return out[0] if out else None
