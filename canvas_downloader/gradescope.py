"""Gradescope: download your submitted work (graded PDFs, code zips, autograder results).

Gradescope has no public student API, so this scrapes the web UI with your session.
Georgia Tech accounts normally sign in through SSO, so the most reliable way to
authenticate is to paste the Cookie header from a logged-in browser into
GRADESCOPE_COOKIE. Email/password works only if you set a Gradescope password.
"""
from __future__ import annotations

import html as htmllib
import json
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from . import html_render as H
from . import progress, throttle
from .config import Config
from .utils import download_stream, fmt_date, human_size, log, make_session, safe_name, write_json, write_text

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
esc = H.esc
SCORE_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")
SUB_RE = re.compile(r"/courses/(\d+)/assignments/(\d+)/submissions/(\d+)")
CODE_RE = re.compile(r"\b([A-Z]{2,4})\s*[-_ ]?\s*(\d{4}[A-Z]?)\b")


class GradescopeError(Exception):
    pass


def course_codes(*texts: str) -> set[str]:
    out = set()
    for t in texts:
        for a, b in CODE_RE.findall((t or "").upper()):
            out.add(a + b)
    return out


class Gradescope:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base = cfg.gradescope_url
        self.http = make_session(BROWSER_UA)
        # For guessed URLs: no retries (a 500 there means "no such file", not a hiccup).
        self.quick = requests.Session()
        self.quick.headers.update(self.http.headers)
        self.quick.cookies = self.http.cookies

    # ------------------------------------------------------------- auth
    def cookie_login(self) -> bool:
        """Use GRADESCOPE_COOKIE. True if it's a logged-in session."""
        if not self.cfg.gradescope_cookie:
            return False
        host = self.base.split("://", 1)[-1]
        for part in self.cfg.gradescope_cookie.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                self.http.cookies.set(k, v, domain=host)
        return self._logged_in()

    def login(self) -> None:
        if self.cfg.gradescope_cookie:
            if self.cookie_login():
                return
            log.warning("Gradescope cookie did not work (expired?); trying email/password")
        if self.cfg.gradescope_email and self.cfg.gradescope_password:
            r = self.http.get(self.base + "/login", timeout=30)
            tok = BeautifulSoup(r.text, "html.parser").find("input", {"name": "authenticity_token"})
            data = {
                "utf8": "✓",
                "authenticity_token": tok["value"] if tok else "",
                "session[email]": self.cfg.gradescope_email,
                "session[password]": self.cfg.gradescope_password,
                "session[remember_me]": "0",
                "commit": "Log In",
                "session[remember_me_sso]": "0",
            }
            self.http.post(self.base + "/login", data=data, timeout=30)
            if self._logged_in():
                return
        raise GradescopeError("Gradescope login failed. Set GRADESCOPE_COOKIE (see README) or GRADESCOPE_EMAIL/PASSWORD.")

    def _logged_in(self) -> bool:
        try:
            r = self.http.get(self.base + "/account", timeout=30, allow_redirects=True)
        except requests.RequestException:
            return False
        return r.ok and "/login" not in r.url and ("courseBox" in r.text or "Log Out" in r.text or "/logout" in r.text)

    def _get(self, path: str) -> Optional[requests.Response]:
        for attempt in range(4):
            try:
                with throttle.gradescope.slot():  # adaptive: slows down on 429/5xx/timeouts
                    r = self.http.get(urljoin(self.base, path), timeout=60)
                    throttle.observe(r, throttle.gradescope)
            except requests.RequestException as e:
                throttle.gradescope.error()
                log.debug("gradescope GET %s failed: %s", path, e)
                return None
            if r.status_code == 429:
                time.sleep(min(2 ** attempt, 20))
                continue
            return r if r.ok else None
        return None

    # ---------------------------------------------------------- listing
    def courses(self) -> list[dict]:
        r = self._get("/account")
        if not r:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out: dict[str, dict] = {}
        for box in soup.select("a.courseBox[href]"):
            m = re.search(r"/courses/(\d+)", box["href"])
            if not m:
                continue
            term_el = box.find_previous(class_="courseList--term")
            heading = box.find_previous(["h1", "h2"], class_=re.compile("pageHeading|courseList--heading"))
            role = "instructor" if heading and "instructor" in heading.get_text().lower() else "student"
            short = box.select_one(".courseBox--shortname")
            name = box.select_one(".courseBox--name")
            out[m.group(1)] = {
                "id": m.group(1),
                "shortname": short.get_text(strip=True) if short else box.get_text(" ", strip=True)[:60],
                "name": name.get_text(strip=True) if name else "",
                "term": term_el.get_text(strip=True) if term_el else "",
                "role": role,
            }
        return list(out.values())

    def assignments(self, course_id: str) -> list[dict]:
        r = self._get(f"/courses/{course_id}")
        if not r:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.select("#assignments-student-table tbody tr") or soup.select("table tbody tr")
        out = []
        for tr in rows:
            head = tr.find("th") or tr.find("td")
            if not head:
                continue
            title = head.get_text(" ", strip=True)
            a = head.find("a", href=True)
            sub = SUB_RE.search(a["href"]) if a else None
            aid = None
            if sub:
                aid = sub.group(2)
            else:
                btn = tr.find(attrs={"data-assignment-id": True})
                if btn:
                    aid = btn["data-assignment-id"]
                elif a:
                    m = re.search(r"/assignments/(\d+)", a["href"])
                    aid = m.group(1) if m else None
            status_el = tr.select_one(".submissionStatus") or tr
            status_txt = status_el.get_text(" ", strip=True)
            sm = SCORE_RE.search(status_txt)
            times = {}
            for t in tr.find_all("time"):
                cls = " ".join(t.get("class") or [])
                key = "release" if "release" in cls.lower() else "due" if "due" in cls.lower() else "late_due" if "late" in cls.lower() else "time"
                times.setdefault(key, t.get("datetime") or t.get_text(strip=True))
            out.append({
                "assignment_id": aid,
                "submission_id": sub.group(3) if sub else None,
                "title": title,
                "score": float(sm.group(1)) if sm else None,
                "max_score": float(sm.group(2)) if sm else None,
                "status": status_txt if not sm else "Graded",
                "released": times.get("release"),
                "due": times.get("due"),
            })
        if not out:
            # Newer React-rendered page: look for JSON props with assignment data.
            for el in soup.find_all(attrs={"data-react-props": True}):
                try:
                    props = json.loads(htmllib.unescape(el["data-react-props"]))
                except ValueError:
                    continue
                for asg in _find_list(props, "assignments"):
                    sub_url = str(asg.get("submission_url") or asg.get("url") or "")
                    m = SUB_RE.search(sub_url)
                    out.append({"assignment_id": str(asg.get("id")), "submission_id": m.group(3) if m else None,
                                "title": asg.get("title") or asg.get("name") or "Assignment",
                                "score": asg.get("score"), "max_score": asg.get("total_points") or asg.get("max_score"),
                                "status": asg.get("status") or "", "released": asg.get("release_date"), "due": asg.get("due_date")})
        return out

    # --------------------------------------------------------- download
    def download_submission(self, course_id: str, a: dict, folder: Path) -> dict:
        """Save the graded copy / submitted files / autograder results for one assignment."""
        sid, aid = a["submission_id"], a["assignment_id"]
        sub_path = f"/courses/{course_id}/assignments/{aid}/submissions/{sid}"
        result: dict[str, Any] = {"files": [], "props": None}
        r = self._get(sub_path)
        if not r:
            return result
        soup = BeautifulSoup(r.text, "html.parser")
        all_props: list[dict] = []
        for el in soup.find_all(attrs={"data-react-props": True}):
            try:
                p = json.loads(htmllib.unescape(el["data-react-props"]))
            except ValueError:
                continue
            if isinstance(p, dict):
                all_props.append(p)
        props: dict = max(all_props, key=lambda p: len(json.dumps(p)), default={})
        if props:
            write_json(folder / "submission_data.json", props)
            result["props"] = props
        asg = props.get("assignment") if isinstance(props.get("assignment"), dict) else {}
        fmt = str(asg.get("submission_format") or asg.get("type") or "").lower()
        paths = props.get("paths") if isinstance(props.get("paths"), dict) else {}

        candidates: dict[str, str] = {}
        for link in soup.find_all("a", href=True):
            href = link["href"]
            text = link.get_text(" ", strip=True).lower()
            if f"/submissions/{sid}" in href and (href.endswith(".pdf") or "zip_download" in href or "download" in href or "download" in text):
                candidates[urljoin(self.base, href)] = text
        for p in all_props:
            for url in _find_urls(p):
                if f"/submissions/{sid}" in url and any(k in url for k in (".pdf", ".zip", "zip_download", "/download")) \
                        and not url.endswith((".json", "/select_pages")):
                    if url.endswith(".pdf") and fmt == "code" and not props.get("pdf_attachment"):
                        continue  # code submissions have no graded PDF (the URL returns 500)
                    candidates.setdefault(urljoin(self.base, url), "")
        guessed = False
        if not candidates:
            guessed = True
            if fmt == "code":
                candidates[urljoin(self.base, sub_path + ".zip")] = "submission"
            else:
                candidates[urljoin(self.base, paths.get("graded_pdf_path") or sub_path + ".pdf")] = "graded copy"
        title = safe_name(a["title"], 80)
        for url, text in candidates.items():
            if url.endswith(".pdf") or "graded" in text:
                name = f"{title} - graded copy.pdf"
            elif "zip" in url:
                name = f"{title} - submission.zip"
            else:
                name = None
            got = self._download(url, folder, name, quick=guessed)
            if got:
                result["files"].append(got)
        # Submitted source files shown in the code viewer (programming assignments).
        text_files = [tf for p in all_props for tf in (p.get("text_files") or p.get("files") or []) if isinstance(tf, dict)]
        if fmt == "code" and not text_files and not result["files"] and paths.get("submission_react_path"):
            try:
                rj = self.quick.get(urljoin(self.base, paths["submission_react_path"]), timeout=60,
                                    headers={"Accept": "application/json"})
                data = rj.json() if rj.ok else {}
            except (requests.RequestException, ValueError):
                data = {}
            text_files = [tf for tf in _find_list(data, "text_files") + _find_list(data, "files") if isinstance(tf, dict)]
        for tf in text_files:
            f = tf.get("file") if isinstance(tf.get("file"), dict) else tf
            url = f.get("url") if isinstance(f, dict) else None
            name = (f.get("path") or f.get("filename") or "").strip("/") if isinstance(f, dict) else ""
            if url and name:
                dest = folder / "files" / Path(*[safe_name(x) for x in name.split("/")])
                if download_stream(self.http, urljoin(self.base, url), dest, limiter=throttle.gradescope):
                    result["files"].append(dest)
        return result

    def _download(self, url: str, folder: Path, name: Optional[str], quick: bool = False) -> Optional[Path]:
        if name and (folder / name).exists():
            return folder / name  # downloaded by an earlier run
        try:
            with throttle.gradescope.slot(), (self.quick if quick else self.http).get(url, stream=True, timeout=180) as r:
                if r.status_code in (429, 503):
                    throttle.observe(r, throttle.gradescope)
                if not r.ok:
                    log.debug("gradescope %s -> %s", url, r.status_code)
                    return None
                ctype = r.headers.get("Content-Type", "")
                if "text/html" in ctype:
                    return None
                if not name:
                    cd = r.headers.get("Content-Disposition", "")
                    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
                    name = safe_name(requests.utils.unquote(m.group(1))) if m else safe_name(url.rsplit("/", 1)[-1] or "download")
                dest = folder / name
                if dest.exists():
                    return dest  # downloaded by an earlier run: never overwritten
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_name(dest.name + ".part")
                with open(part, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
                part.replace(dest)
                return dest
        except (requests.RequestException, OSError) as e:
            log.debug("gradescope download failed %s: %s", url, e)
            return None

    # ---------------------------------------------------------- archive
    def archive_course(self, course: dict, out_dir: Path, *, course_root: Optional[Path], course_title: str,
                       archive_root: Path) -> list[Path]:
        """Download one course. Returns the list of HTML pages written (for PDF export)."""
        log.info("  ◆ Gradescope: %s %s", course["shortname"], f"({course['term']})" if course["term"] else "")
        asgs = self.assignments(course["id"])
        write_json(out_dir / "_data" / "assignments.json", asgs)
        nav = {"index.html", "assignments/index.html", "grades.html", "gradescope/index.html"} if course_root else None
        pages: list[Path] = []

        def page(title: str, body: str, cur: Path) -> None:
            write_text(cur, H.page(title, body, cur_file=cur, course_root=course_root, course_title=course_title,
                                   archive_root=archive_root, nav_present=nav))
            pages.append(cur)

        idx = out_dir / "index.html"
        rows = []
        pbar = progress.bar("  gradescope", total=len(asgs), unit="asg")
        for a in asgs:
            pbar.update(1)
            folder = out_dir / safe_name(a["title"], 60)
            summary = folder / "summary.html"
            if a["submission_id"]:
                res = self.download_submission(course["id"], a, folder)
                page(a["title"], self._summary_html(a, res, summary), summary)
                link = H.link(summary, a["title"], idx)
            else:
                link = esc(a["title"])
            score = f"{_n(a['score'])} / {_n(a['max_score'])}" if a["score"] is not None else ""
            rows.append([link, esc(score), esc(a["status"] if a["score"] is None else ""), esc(fmt_date(a["due"]))])
        pbar.close()
        body = (f'<div class="meta">{esc(course["name"])} · {esc(course["term"])} · '
                f'<a href="{self.base}/courses/{course["id"]}">gradescope.com/courses/{course["id"]}</a></div>')
        body += H.table(["Assignment", "Score", "Status", "Due"], rows, [1]) if rows else '<p class="muted">No assignments.</p>'
        page(f"Gradescope — {course['shortname']}", body, idx)
        return pages

    def _summary_html(self, a: dict, res: dict, cur: Path) -> str:
        out = []
        if a["score"] is not None:
            out.append(f'<div class="card"><b>Score:</b> {_n(a["score"])} / {_n(a["max_score"])}</div>')
        else:
            out.append(f'<div class="card"><b>Status:</b> {esc(a["status"])}</div>')
        files = res.get("files") or []
        if files:
            out.append("<h2>Files</h2><ul>" + "".join(
                f'<li>{H.link(f, f.relative_to(cur.parent).as_posix(), cur)} <span class="muted">{human_size(f.stat().st_size)}</span></li>'
                for f in files) + "</ul>")
            for f in files:
                if f.suffix.lower() == ".pdf":
                    out.append(f'<iframe src="{H.rel(f, cur.parent)}" style="width:100%;height:85vh;border:1px solid #ccc"></iframe>')
                    break
        props = res.get("props") or {}
        # Per-question scores (PDF/online assignments).
        qs = {str(q.get("id")): q for q in _find_list(props, "questions") if isinstance(q, dict)}
        qsubs = [q for q in _find_list(props, "question_submissions") if isinstance(q, dict)]
        if qs and qsubs:
            rows = []
            for qsub in qsubs:
                q = qs.get(str(qsub.get("question_id")), {})
                rows.append([esc(str(q.get("full_index") or q.get("index") or "")), esc(q.get("title") or ""),
                             esc(f"{_n(qsub.get('score'))} / {_n(q.get('weight'))}")])
            out.append("<h2>Questions</h2>" + H.table(["#", "Question", "Score"], rows, [2]))
        # Autograder results (programming assignments).
        results = props.get("results") or props.get("autograder_results") or {}
        if isinstance(results, dict) and (results.get("tests") or results.get("output")):
            if results.get("output"):
                out.append(f"<h2>Autograder output</h2><pre>{esc(str(results['output']))}</pre>")
            rows = []
            for t in results.get("tests") or []:
                rows.append([esc(str(t.get("name") or t.get("number") or "")), esc(f"{_n(t.get('score'))} / {_n(t.get('max_score'))}"),
                             esc(str(t.get("status") or "")), f"<pre>{esc(str(t.get('output') or ''))}</pre>"])
            if rows:
                out.append("<h2>Autograder tests</h2>" + H.table(["Test", "Score", "Status", "Output"], rows, [1]))
        if props:
            out.append(H.json_block(props, "All submission data from Gradescope"))
        return "".join(out)


def _n(v: Any) -> str:
    if v is None:
        return "–"
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else f"{f:g}"
    except (TypeError, ValueError):
        return str(v)


def _find_list(obj: Any, key: str) -> list:
    """Find the first list under `key` anywhere in a nested JSON structure."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if isinstance(o.get(key), list):
                return o[key]
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return []


def _find_urls(obj: Any) -> list[str]:
    out, stack = [], [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
        elif isinstance(o, str) and (o.startswith("/courses/") or o.startswith("https://")):
            out.append(o)
    return out


def match_canvas_course(gs: dict, canvas_courses: list[tuple[dict, Path]]) -> Optional[tuple[dict, Path]]:
    codes = course_codes(gs["shortname"], gs["name"])
    if not codes:
        return None
    best = None
    for c, d in canvas_courses:
        ccodes = course_codes(c.get("course_code") or "", c.get("name") or "")
        if not codes & ccodes:
            continue
        cterm = ((c.get("term") or {}).get("name") or "").lower()
        if gs["term"] and cterm and gs["term"].lower() == cterm:
            return c, d
        if not gs["term"] or not cterm:
            best = best or (c, d)
    return best
