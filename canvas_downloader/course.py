"""Archive a single Canvas course into a browsable folder."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import mimetypes
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import html_render as H
from . import progress
from .canvas_api import Canvas, CanvasError
from .config import Config
from .kaltura import KalturaSession, find_media_gallery_tool
from .links import KALTURA_ID, classify, is_kaltura_url, kaltura_entry
from .utils import (
    download_stream,
    fmt_date,
    glob_escape,
    human_size,
    log,
    make_session,
    read_json,
    rel,
    safe_name,
    unique_path,
    write_json,
    write_text,
)

esc = H.esc


def course_title(course: dict) -> str:
    name = (course.get("name") or "").strip()
    code = (course.get("course_code") or "").strip()
    if code and name and not name.lower().startswith(code.lower()):
        return f"{code} - {name}"
    return name or code or f"Course {course.get('id')}"


def term_name(course: dict) -> str:
    t = (course.get("term") or {}).get("name") or ""
    if not t or t.lower() in ("default term", "default"):
        start = course.get("start_at") or course.get("created_at") or ""
        return f"Other ({start[:4]})" if start else "Other"
    return t


class CourseArchiver:
    def __init__(self, canvas: Canvas, course: dict, course_dir: Path, archive_root: Path, cfg: Config,
                 prefetched_files: Optional[list[dict]] = None):
        self.c = canvas
        self.prefetched_files = prefetched_files  # Files list from the size pre-scan (avoids a second fetch)
        self.stats = {"files": 0, "failed": 0, "videos": 0, "pdfs": 0, "bytes": 0}
        self._stats_lock = threading.Lock()
        self.course = course
        self.cid: int = course["id"]
        self.dir = course_dir
        self.root = archive_root
        self.cfg = cfg
        self.title = course_title(course)
        self.host = urlparse(canvas.base).netloc
        self.data_dir = self.dir / "_data"
        self.plain = make_session()  # no Authorization header – for third-party hosts

        self.taken: set[str] = set()
        self.files: dict[int, Path] = {}
        self.file_meta: dict[int, dict] = {}
        self.pages: list[dict] = []
        self.page_paths: dict[str, Path] = {}
        self.assignments: list[dict] = []
        self.assignment_groups: list[dict] = []
        self.assignment_paths: dict[int, Path] = {}
        self.submissions: dict[int, dict] = {}
        self.quizzes: list[dict] = []
        self.quiz_paths: dict[int, Path] = {}
        self.quiz_subs: dict[int, list[dict]] = {}
        self.quiz_questions: dict[int, list[dict]] = {}
        self.discussions: list[dict] = []
        self.announcements: list[dict] = []
        self.discussion_paths: dict[int, Path] = {}
        self.discussion_views: dict[int, dict] = {}
        self.modules: list[dict] = []
        self.module_item_targets: dict[int, Optional[Path]] = {}
        self.media_objects: dict[str, dict] = {}
        self.media_object_paths: dict[str, Path] = {}
        self.kaltura_launch: dict[str, str] = {}  # entry id -> URL it was embedded with
        self.kaltura_paths: dict[str, Path] = {}
        self.gallery: list[tuple[dict, Optional[Path]]] = []
        self.assets: dict[str, Optional[Path]] = {}
        self.enrollment: dict = {}
        self.notes: list[str] = []        # problems: things that should have downloaded but didn't
        self.info_notes: list[str] = []   # informational: hidden Files tab, instructor-locked files, …
        # What previous runs recorded per video (failures are retried; replaced videos re-downloaded).
        self.media_state: dict[str, dict] = read_json(self.data_dir / "media_state.json", {}) or {}
        self.rendered: list[Path] = []
        self._kaltura: Optional[KalturaSession] = None

    # ================================================================ driver
    def run(self) -> None:
        log.info("● %s  [%s]", self.title, term_name(self.course))
        self.dir.mkdir(parents=True, exist_ok=True)
        write_json(self.data_dir / "course.json", self.course)
        steps = [
            ("files", self.fetch_files),
            ("pages", self.fetch_pages),
            ("assignments", self.fetch_assignments),
            ("quizzes", self.fetch_quizzes),
            ("discussions", self.fetch_discussions),
            ("modules", self.fetch_modules),
            ("grades", self.fetch_grades),
            ("media", self.fetch_media_objects),
        ]
        for name, fn in steps:
            if name in self.cfg.skip:
                continue
            self._step(f"Fetching {name}", fn)
        self._step("Downloading files", self.download_course_files)
        self._step("Scanning content", self.scan_content)
        self._step("Downloading submissions", self.download_submissions)
        if "media" not in self.cfg.skip:
            self._step("Downloading media", self.download_media)
        progress.check_abort()
        self.render_all()

    def _step(self, what: str, fn) -> None:
        """Run one step; a failure is noted but doesn't lose the rest of the course."""
        progress.check_abort()
        try:
            fn()
        except CanvasError:
            raise
        except Exception as e:
            log.exception("  ! %s failed: %s", what.lower(), e)
            self.notes.append(f"{what} failed: {e}")

    # ============================================================== fetching
    def fetch_files(self) -> None:
        folders = {f["id"]: f for f in self.c.paginate(f"courses/{self.cid}/folders")}
        files = self.prefetched_files if self.prefetched_files is not None else self.c.list(f"courses/{self.cid}/files")
        write_json(self.data_dir / "folders.json", list(folders.values()))
        write_json(self.data_dir / "files.json", files)
        if not files:
            self.info_notes.append("The Files list is hidden or empty; files were collected from course content instead.")
        for f in sorted(files, key=lambda x: x["id"]):
            folder = folders.get(f.get("folder_id"), {})
            parts = (folder.get("full_name") or "course files").split("/")[1:]  # drop "course files"
            sub = Path(*[safe_name(p) for p in parts]) if parts else Path()
            self._register_file(f, self.dir / "files" / sub)
        log.info("  files: %d", len(files))

    def _register_file(self, f: dict, folder: Path) -> Path:
        fid = int(f["id"])
        if fid in self.files:
            return self.files[fid]
        name = safe_name(f.get("display_name") or f.get("filename") or f"file_{fid}", 90)
        path = unique_path(folder / name, self.taken)
        self.files[fid] = path
        self.file_meta[fid] = f
        return path

    def fetch_pages(self) -> None:
        listing = self.c.list(f"courses/{self.cid}/pages", {"sort": "title"})
        for p in listing:
            full = self.c.get(f"courses/{self.cid}/pages/{p['url']}") or p
            self.pages.append(full)
            path = unique_path(self.dir / "pages" / (safe_name(full.get("title") or p["url"]) + ".html"), self.taken)
            for key in (full.get("url"), str(full.get("page_id", "")), (full.get("title") or "").lower()):
                if key:
                    self.page_paths[key.lower()] = path
            if full.get("front_page"):
                self.page_paths["__front__"] = path
        write_json(self.data_dir / "pages.json", self.pages)
        log.info("  pages: %d", len(self.pages))

    def fetch_assignments(self) -> None:
        self.assignment_groups = self.c.list(f"courses/{self.cid}/assignment_groups")
        self.assignments = self.c.list(
            f"courses/{self.cid}/assignments",
            [("include[]", "submission"), ("include[]", "score_statistics"), ("include[]", "all_dates"), ("order_by", "due_at")],
        )
        subs = self.c.list(
            f"courses/{self.cid}/students/submissions",
            [("student_ids[]", "self"), ("include[]", "submission_history"), ("include[]", "submission_comments"),
             ("include[]", "rubric_assessment"), ("include[]", "visibility")],
        )
        for s in subs:
            self.submissions[int(s["assignment_id"])] = s
        for a in self.assignments:
            aid = int(a["id"])
            if aid not in self.submissions:
                s = a.get("submission")
                full = self.c.get(
                    f"courses/{self.cid}/assignments/{aid}/submissions/self",
                    [("include[]", "submission_history"), ("include[]", "submission_comments"), ("include[]", "rubric_assessment")],
                )
                if full or s:
                    self.submissions[aid] = full or s
            d = unique_path(self.dir / "assignments" / safe_name(a.get("name"), 60), self.taken)
            self.assignment_paths[aid] = d / "index.html"
        for sub in self.submissions.values():  # Canvas occasionally returns null list entries
            for key in ("submission_history", "submission_comments", "attachments"):
                if isinstance(sub.get(key), list):
                    sub[key] = [x for x in sub[key] if x]
            for h in sub.get("submission_history") or []:
                if isinstance(h.get("attachments"), list):
                    h["attachments"] = [x for x in h["attachments"] if x]
        write_json(self.data_dir / "assignment_groups.json", self.assignment_groups)
        write_json(self.data_dir / "assignments.json", self.assignments)
        write_json(self.data_dir / "submissions.json", list(self.submissions.values()))
        log.info("  assignments: %d (submissions: %d)", len(self.assignments),
                 sum(1 for s in self.submissions.values() if s.get("workflow_state") not in (None, "unsubmitted")))

    def fetch_quizzes(self) -> None:
        self.quizzes = self.c.list(f"courses/{self.cid}/quizzes")
        for q in self.quizzes:
            qid = int(q["id"])
            self.quiz_paths[qid] = unique_path(self.dir / "quizzes" / (safe_name(q.get("title"), 80) + ".html"), self.taken)
            data = self.c.get(f"courses/{self.cid}/quizzes/{qid}/submissions") or {}
            subs = data.get("quiz_submissions", []) if isinstance(data, dict) else []
            self.quiz_subs[qid] = subs
            # Questions are only exposed to students for some quiz settings; try anyway.
            params: list = []
            if subs:
                last = max(subs, key=lambda s: s.get("attempt") or 0)
                params = [("quiz_submission_id", last["id"]), ("quiz_submission_attempt", last.get("attempt") or 1)]
            qs = self.c.list(f"courses/{self.cid}/quizzes/{qid}/questions", params)
            if qs:
                self.quiz_questions[qid] = qs
        write_json(self.data_dir / "quizzes.json", {"quizzes": self.quizzes, "submissions": self.quiz_subs, "questions": self.quiz_questions})
        log.info("  quizzes: %d", len(self.quizzes))

    def fetch_discussions(self) -> None:
        self.discussions = self.c.list(f"courses/{self.cid}/discussion_topics")
        self.announcements = self.c.list(f"courses/{self.cid}/discussion_topics", {"only_announcements": "true"})
        for t in self.discussions:
            self.discussion_paths[int(t["id"])] = unique_path(
                self.dir / "discussions" / (safe_name(t.get("title"), 80) + ".html"), self.taken)
        for t in self.announcements:
            date = (t.get("posted_at") or t.get("created_at") or "")[:10]
            self.discussion_paths[int(t["id"])] = unique_path(
                self.dir / "announcements" / (safe_name(f"{date} {t.get('title')}", 90) + ".html"), self.taken)
        for t in self.discussions + self.announcements:
            if t.get("discussion_subentry_count", 1) or t.get("discussion_type"):
                view = self.c.get(f"courses/{self.cid}/discussion_topics/{t['id']}/view", {"include_new_entries": 1})
                if view:
                    self.discussion_views[int(t["id"])] = view
        write_json(self.data_dir / "discussions.json", {"discussions": self.discussions, "announcements": self.announcements,
                                                        "views": self.discussion_views})
        log.info("  discussions: %d, announcements: %d", len(self.discussions), len(self.announcements))

    def fetch_modules(self) -> None:
        self.modules = self.c.list(f"courses/{self.cid}/modules", [("include[]", "items"), ("include[]", "content_details")])
        for m in self.modules:
            if "items" not in m or m.get("items") is None:
                m["items"] = self.c.list(f"courses/{self.cid}/modules/{m['id']}/items", {"include[]": "content_details"})
        write_json(self.data_dir / "modules.json", self.modules)
        log.info("  modules: %d", len(self.modules))

    def fetch_grades(self) -> None:
        enr = self.c.list(f"courses/{self.cid}/enrollments", {"user_id": "self"})
        student = [e for e in enr if e.get("type") == "StudentEnrollment"] or enr
        self.enrollment = student[0] if student else {}
        if not self.enrollment:
            for e in self.course.get("enrollments") or []:
                self.enrollment = {"grades": {"current_score": e.get("computed_current_score"),
                                              "final_score": e.get("computed_final_score"),
                                              "current_grade": e.get("computed_current_grade"),
                                              "final_grade": e.get("computed_final_grade")}}
        write_json(self.data_dir / "enrollment.json", self.enrollment)

    def fetch_media_objects(self) -> None:
        for mo in self.c.paginate(f"courses/{self.cid}/media_objects"):
            if mo.get("media_id"):
                self.media_objects[mo["media_id"]] = mo
        write_json(self.data_dir / "media_objects.json", list(self.media_objects.values()))

    # ============================================================= downloads
    def _download_files(self, fids: Iterable[int], counted: bool = False, label: str = "  files") -> None:
        jobs = []
        for fid in fids:
            meta = self.file_meta.get(fid) or {}
            if not meta.get("url"):
                if meta.get("locked_for_user"):
                    self.info_notes.append(f"Locked by the instructor (tried again on each run): {meta.get('display_name')} — "
                                           f"{meta.get('lock_explanation') or 'locked'}")
                continue
            jobs.append((meta["url"], self.files[fid], meta.get("size")))

        def go(job):
            url, path, size = job
            ok = download_stream(self.c.session, url, path, expected_size=size, counted=counted)
            with self._stats_lock:
                self.stats["files" if ok else "failed"] += 1
            if not ok:
                self.notes.append(f"Could not download {path.name}")

        if not jobs:
            return
        go = progress.bind(go)
        # Plenty of threads; throttle.files decides how many actually download at once.
        with ThreadPoolExecutor(max_workers=max(1, min(self.cfg.workers, 24, len(jobs)))) as ex, \
                progress.bar(label, total=len(jobs), unit="file") as pbar:
            for fut in as_completed([ex.submit(go, j) for j in jobs]):
                fut.result()
                pbar.update(1)

    def download_course_files(self) -> None:
        if self.files:
            log.info("  downloading %d files…", len(self.files))
        self._download_files(list(self.files), counted=self.prefetched_files is not None)

    def ensure_files(self, fids: Iterable[int]) -> None:
        """Fetch metadata & download files referenced from content that weren't in the Files list."""
        new = []
        todo = [fid for fid in sorted(set(fids)) if fid not in self.files]
        lookup = progress.bind(lambda fid: self.c.file(fid, self.cid))
        with ThreadPoolExecutor(max_workers=max(1, min(16, len(todo) or 1))) as ex:  # gated by throttle.api
            metas = list(ex.map(lookup, todo))
        for fid, meta in zip(todo, metas):
            if not meta:
                self.files.setdefault(fid, None)  # type: ignore[arg-type]
                continue
            self._register_file(meta, self.dir / "files" / "_from_course_content")
            new.append(fid)
        if new:
            log.info("  downloading %d files referenced from course content…", len(new))
            self._download_files(new, label="  linked files")

    def save_attachment(self, att: dict, folder: Path) -> Optional[Path]:
        """Download an attachment object (submission/discussion/comment)."""
        if not att or not att.get("url"):
            return None
        fid = att.get("id")
        if fid and int(fid) in self.files and self.files[int(fid)] and self.files[int(fid)].exists():
            return self.files[int(fid)]
        name = safe_name(att.get("display_name") or att.get("filename") or f"attachment_{fid}", 90)
        path = folder / name
        if str(path).lower() in self.taken and not path.exists():
            path = unique_path(path, self.taken)
        else:
            self.taken.add(str(path).lower())
        if download_stream(self.c.session, att["url"], path, expected_size=att.get("size")):
            if fid:
                self.files[int(fid)] = path
            return path
        return None

    # ------------------------------------------------------- content scan
    def _html_sources(self) -> Iterable[str]:
        yield self.course.get("syllabus_body") or ""
        for p in self.pages:
            yield p.get("body") or ""
        for a in self.assignments:
            yield a.get("description") or ""
        for q in self.quizzes:
            yield q.get("description") or ""
        for qs in self.quiz_questions.values():
            for q in qs:
                yield q.get("question_text") or ""
        for t in self.discussions + self.announcements:
            yield t.get("message") or ""
        for view in self.discussion_views.values():
            stack = list(view.get("view") or [])
            while stack:
                e = stack.pop()
                yield e.get("message") or ""
                stack.extend(e.get("replies") or [])

    def scan_content(self) -> None:
        file_ids: set[int] = set()
        for frag in self._html_sources():
            if not frag:
                continue
            soup = BeautifulSoup(frag, "html.parser")
            for tag in soup.find_all(True):
                for attr in ("href", "src", "data", "data-api-endpoint", "data-media-id"):
                    url = tag.get(attr)
                    if not url:
                        continue
                    if attr == "data-media-id":
                        self.kaltura_launch.setdefault(url, "")
                        continue
                    lk = classify(url, self.host)
                    if not lk:
                        continue
                    if lk.kind == "file":
                        file_ids.add(int(lk.ident))
                    elif lk.kind == "kaltura":
                        self.kaltura_launch.setdefault(lk.ident, self._inner_launch_url(url))
        for m in self.modules:
            for it in m.get("items") or []:
                if it.get("type") == "File" and it.get("content_id"):
                    file_ids.add(int(it["content_id"]))
                for key in ("external_url", "url"):
                    u = it.get(key) or ""
                    if is_kaltura_url(u) and kaltura_entry(u):
                        self.kaltura_launch.setdefault(kaltura_entry(u), self._inner_launch_url(u))
        for t in self.discussions + self.announcements:
            for att in t.get("attachments") or []:
                self.save_attachment(att, self.dir / "discussions" / "_attachments")
        for view in self.discussion_views.values():
            stack = list(view.get("view") or [])
            while stack:
                e = stack.pop()
                for att in ([e["attachment"]] if e.get("attachment") else []) + (e.get("attachments") or []):
                    self.save_attachment(att, self.dir / "discussions" / "_attachments")
                stack.extend(e.get("replies") or [])
        self.ensure_files(file_ids)

    @staticmethod
    def _inner_launch_url(url: str) -> str:
        """Canvas wraps LTI embeds as /external_tools/retrieve?url=<tool url>; unwrap it."""
        p = urlparse(url)
        if "external_tools/retrieve" in p.path:
            from urllib.parse import parse_qs

            inner = parse_qs(p.query).get("url")
            if inner:
                return inner[0]
        return url

    def download_submissions(self) -> None:
        count = 0
        with_subs = [a for a in self.assignments if self.submissions.get(int(a["id"]))]
        pbar = progress.bar("  submissions", total=len(with_subs), unit="asg")
        for a in with_subs:
            pbar.update(1)
            aid = int(a["id"])
            sub = self.submissions.get(aid)
            base = self.assignment_paths[aid].parent / "submission"
            for att in self._attempts(sub):
                n = att.get("attempt") or 1
                for f in att.get("attachments") or []:
                    if f and self.save_attachment(f, base / f"attempt {n}"):
                        count += 1
                mc = att.get("media_comment")
                if mc and mc.get("url"):
                    ext = mimetypes.guess_extension(mc.get("content-type") or "") or ".mp4"
                    dest = base / f"attempt {n}" / safe_name((mc.get("display_name") or "media submission") + ext)
                    download_stream(self.c.session, mc["url"], dest)
            for com in sub.get("submission_comments") or []:
                if not com:
                    continue
                for f in com.get("attachments") or []:
                    self.save_attachment(f, base / "comments")
                mc = com.get("media_comment")
                if mc and mc.get("url"):
                    ext = mimetypes.guess_extension(mc.get("content-type") or "") or ".mp4"
                    dest = base / "comments" / safe_name(f"media comment {com.get('id')}{ext}")
                    download_stream(self.c.session, mc["url"], dest)
        pbar.close()
        with self._stats_lock:
            self.stats["files"] += count
        if count:
            log.info("  submission files: %d", count)

    @staticmethod
    def _attempts(sub: dict) -> list[dict]:
        hist = [h for h in (sub.get("submission_history") or []) if h and h.get("workflow_state") != "unsubmitted" and h.get("submitted_at")]
        if not hist and sub.get("submitted_at"):
            hist = [sub]
        return sorted(hist, key=lambda h: h.get("attempt") or 0)

    # ----------------------------------------------------------------- media
    def kaltura(self) -> Optional[KalturaSession]:
        if self._kaltura is None:
            self._kaltura = KalturaSession(self.c, self.cid, debug_dir=self.data_dir / "kaltura_debug")
        return self._kaltura

    def _download_videos(self, ks: KalturaSession, items: list[tuple[str, Optional[dict]]], dest: Path,
                         label: str, gallery: bool = False) -> None:
        """Download Kaltura entries in parallel (throttle.video decides how many at once)."""
        retry = [eid for eid, _ in items if (self.media_state.get(eid) or {}).get("status") == "failed"]
        if retry:
            log.info("  retrying %d video(s) that failed in an earlier run", len(retry))

        def one(item):
            eid, meta = item
            progress.check_abort()
            path = ks.download_entry(eid, dest, meta, prev=self.media_state.get(eid))
            info = ks.info.get(eid, {})
            entry = {**(meta or {}), **{k: v for k, v in info.items() if v}} if gallery else None
            return eid, path, info, entry

        results: dict[str, tuple] = {}
        one = progress.bind(one)
        with ThreadPoolExecutor(max_workers=max(1, min(self.cfg.parallel_videos, len(items) or 1))) as ex, \
                progress.bar(label, total=len(items), unit="video") as pbar:
            for fut in as_completed([ex.submit(one, it) for it in items]):
                eid, path, info, entry = fut.result()
                results[eid] = (path, entry)
                self._record_media(eid, path, info)
                if path:
                    self.kaltura_paths[eid] = path
                    with self._stats_lock:
                        self.stats["videos"] += 1
                else:
                    self.notes.append(f"Video not downloaded: {info.get('name') or eid} [{eid}]"
                                      + (f" — {info['error']}" if info.get("error") else "")
                                      + (f" ({info['url']})" if info.get("url") else ""))
                pbar.update(1)
        recovered = [eid for eid in retry if results.get(eid, (None,))[0]]
        if recovered:
            log.info("  ✓ %d previously failed video(s) downloaded now", len(recovered))
        if gallery:  # keep the gallery's own order
            self.gallery.extend((results[eid][1], results[eid][0]) for eid, _ in items)

    def _record_media(self, eid: str, path: Optional[Path], info: dict) -> None:
        old = self.media_state.get(eid) or {}
        rec = {k: v for k, v in info.items() if v not in (None, "")}
        rec["status"] = "ok" if path else "failed"
        rec["file"] = path.relative_to(self.dir).as_posix() if path else old.get("file")
        rec["tries"] = 0 if path else int(old.get("tries") or 0) + 1
        rec["checked"] = __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds")
        with self._stats_lock:
            self.media_state[eid] = rec

    def download_media(self) -> None:
        media_dir = self.dir / "media"
        ks = self.kaltura()
        try:
            # 1) Media Gallery tab
            tool_id = find_media_gallery_tool(self.c, self.course)
            if tool_id:
                log.info("  media gallery: launching Kaltura…")
                if ks.launch(tool_id=tool_id):
                    entries = ks.gallery_entries()
                    log.info("  media gallery: %d entries", len(entries))
                    self._download_videos(ks, [(e["id"], e) for e in entries], media_dir, "  media gallery", gallery=True)
                else:
                    log.warning("  ! could not open the Media Gallery (details in _data/kaltura_debug/)")
                    self.notes.append("Could not open the Media Gallery (Kaltura launch failed); see _data/kaltura_debug/.")
            # 2) Kaltura videos embedded in pages/assignments/modules ("m-…" ids are Canvas media, step 3)
            pending = {eid: u for eid, u in self.kaltura_launch.items()
                       if eid not in self.kaltura_paths and re.fullmatch(KALTURA_ID, eid)}
            if pending:
                log.info("  embedded Kaltura videos: %d", len(pending))
                for u in pending.values():
                    ks.note_embed_url(u)  # partner id etc. from player URLs
                if not ks.ks:
                    # LTI-embedded videos (KAF "browse and embed") can open a Kaltura session
                    for url in dict.fromkeys(u for u in pending.values() if u and ks.is_lti_url(u)):
                        if ks.launch(url=url):
                            break
                self._download_videos(ks, [(eid, None) for eid in pending], media_dir / "embedded", "  embedded videos")
            # 3) Canvas's own media (recordings/uploads in the rich content editor: "m-…" ids)
            self._download_canvas_media(media_dir / "canvas")
        finally:
            write_json(self.data_dir / "media_state.json", self.media_state)

    def _download_canvas_media(self, folder: Path) -> None:
        ids = list(self.media_objects) + [m for m in self.kaltura_launch if m.startswith("m-") and m not in self.media_objects]
        for mid in ids:
            progress.check_abort()
            mo = self.media_objects.get(mid)
            if not (mo and mo.get("media_sources")):
                # Not in the course's media list (or the list is hidden): ask the player's info endpoint.
                try:
                    r = self.c.session.get(f"{self.c.base}/media_objects/{mid}/info", timeout=60)
                    mo = self.c.parse(r) if r.ok else None
                except requests.RequestException:
                    mo = None
                if mo:
                    self.media_objects[mid] = mo
            srcs = sorted((mo or {}).get("media_sources") or [], key=lambda s: int(s.get("bitrate") or 0), reverse=True)
            title = (mo or {}).get("title") or (mo or {}).get("user_entered_title") or mid
            path = None
            for src in srcs:
                ext = "." + (src.get("fileExt") or "mp4")
                dest = folder / safe_name(f"{Path(title).stem if Path(title).suffix else title} [{mid}]{ext}", 120)
                legacy = folder / safe_name(f"{title} [{mid}]{ext}")  # name used by earlier versions
                if legacy.exists() and not dest.exists():
                    dest = legacy
                if download_stream(self.c.session, src["url"], dest):
                    path = dest
                    break
            self._record_media(mid, path, {"name": title, "error": None if path else
                                           ("no video sources" if not srcs else "download failed")})
            if path:
                self.media_object_paths[mid] = path
                with self._stats_lock:
                    self.stats["videos"] += 1
                self._canvas_media_captions(mid, path)
            else:
                self.notes.append(f"Canvas media not downloaded: {title} [{mid}]")
        if self.media_objects:
            write_json(self.data_dir / "media_objects.json", list(self.media_objects.values()))

    def _canvas_media_captions(self, mid: str, video: Path) -> None:
        for t in self.c.list(f"media_objects/{mid}/media_tracks") or []:
            text = t.get("content")
            if not text and t.get("url"):
                try:
                    r = self.c.session.get(urljoin(self.c.base + "/", t["url"]), timeout=60)
                    text = r.text if r.ok else None
                except requests.RequestException:
                    text = None
            if not text:
                continue
            if not text.lstrip().startswith("WEBVTT"):
                text = "WEBVTT\n\n" + re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", text)
            label = safe_name(t.get("locale") or t.get("kind") or "captions", 20)
            write_text(video.with_name(f"{video.stem}.{label}.vtt"), text)

    # =============================================================== resolve
    def resolve(self, url: str, tag: str = "a") -> Optional[Path]:
        lk = classify(url, self.host)
        if lk is None:
            if tag == "img":
                return self.asset(url)
            return None
        if lk.course_id and lk.course_id != self.cid:
            return None
        k, ident = lk.kind, lk.ident
        if k == "file":
            p = self.files.get(int(ident))
            return p if p and p.exists() else None
        if k == "page":
            return self.page_paths.get(unquote(ident).lower())
        if k == "assignment":
            return self.assignment_paths.get(int(ident))
        if k == "discussion":
            return self.discussion_paths.get(int(ident))
        if k == "quiz":
            return self.quiz_paths.get(int(ident))
        if k == "module_item":
            return self.module_item_targets.get(int(ident))
        if k == "kaltura":
            return self.kaltura_paths.get(ident)
        if k == "media_object":
            return self.media_object_paths.get(ident) or self.kaltura_paths.get(ident)
        simple = {
            "syllabus": "syllabus.html", "grades": "grades.html", "modules_index": "modules.html",
            "pages_index": "pages/index.html", "assignments_index": "assignments/index.html",
            "quizzes_index": "quizzes/index.html", "discussion_topics_index": "discussions/index.html",
            "announcements_index": "announcements/index.html", "files_index": "files/index.html",
        }
        if k in simple:
            return self.dir / simple[k]
        return None

    def asset(self, url: str) -> Optional[Path]:
        """Download an embedded image (equation images, external images) into _assets/."""
        full = urljoin(self.c.base + "/", url)
        if not full.startswith("http"):
            return None
        if full in self.assets:
            return self.assets[full]
        same = urlparse(full).netloc == self.host
        sess = self.c.session if same else self.plain
        h = hashlib.sha1(full.encode()).hexdigest()[:16]
        have = next(iter(sorted((self.dir / "_assets").glob(h + ".*"))), None) if (self.dir / "_assets").exists() else None
        if have:  # downloaded by an earlier run
            self.assets[full] = have
            return have
        ext = Path(urlparse(full).path).suffix.lower()
        result: Optional[Path] = None
        try:
            r = sess.get(full, timeout=30)
            if r.ok and r.headers.get("Content-Type", "").startswith("image/"):
                if ext not in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp"):
                    ext = mimetypes.guess_extension(r.headers["Content-Type"].split(";")[0]) or ".img"
                result = self.dir / "_assets" / f"{h}{ext}"
                result.parent.mkdir(parents=True, exist_ok=True)
                result.write_bytes(r.content)
        except requests.RequestException:
            pass
        self.assets[full] = result
        return result

    def rw(self, frag: Optional[str], cur: Path) -> str:
        return H.rewrite_html(frag or "", cur, self.resolve)

    # ================================================================ render
    def _page(self, title: str, body: str, cur: Path) -> None:
        self.rendered.append(cur)
        write_text(cur, H.page(title, body, cur_file=cur, course_root=self.dir, course_title=self.title,
                               archive_root=self.root, nav_present=self.nav_present))

    def render_all(self) -> None:
        self._compute_module_targets()
        self.nav_present = {t for t, _ in H.NAV_ITEMS}
        if not any((self.dir / "media").rglob("*.*")) if (self.dir / "media").exists() else True:
            self.nav_present.discard("media/index.html")
        if not (self.dir / "gradescope" / "index.html").exists():
            self.nav_present.discard("gradescope/index.html")
        if not self.quizzes:
            self.nav_present.discard("quizzes/index.html")
        renders = [self.render_pages, self.render_assignments, self.render_quizzes, self.render_discussions,
                   self.render_modules, self.render_grades, self.render_files, self.render_media,
                   self.render_syllabus, self.render_home]
        for fn in renders:
            try:
                fn()
            except Exception as e:
                log.exception("  ! rendering %s failed: %s", fn.__name__, e)

    def _compute_module_targets(self) -> None:
        for m in self.modules:
            for it in m.get("items") or []:
                t = it.get("type")
                target = None
                if t == "File" and it.get("content_id"):
                    p = self.files.get(int(it["content_id"]))
                    target = p if p and p.exists() else None
                elif t == "Page":
                    target = self.page_paths.get((it.get("page_url") or "").lower())
                elif t == "Assignment":
                    target = self.assignment_paths.get(int(it.get("content_id") or 0))
                elif t == "Discussion":
                    target = self.discussion_paths.get(int(it.get("content_id") or 0))
                elif t == "Quiz":
                    target = self.quiz_paths.get(int(it.get("content_id") or 0))
                elif t in ("ExternalTool", "ExternalUrl"):
                    eid = kaltura_entry(it.get("external_url") or it.get("url") or "")
                    target = self.kaltura_paths.get(eid) if eid else None
                self.module_item_targets[int(it["id"])] = target

    # -------------------------------------------------------------- pages
    def render_pages(self) -> None:
        idx = self.dir / "pages" / "index.html"
        rows = []
        for p in sorted(self.pages, key=lambda x: (x.get("title") or "").lower()):
            path = self.page_paths.get((p.get("url") or "").lower())
            if not path:
                continue
            meta = f'<div class="meta">Updated {esc(fmt_date(p.get("updated_at")))}'
            if p.get("front_page"):
                meta += ' · <span class="tag">Front page</span>'
            meta += "</div>"
            body = p.get("body")
            if body is None and p.get("lock_explanation"):
                body = f'<div class="card muted">{p["lock_explanation"]}</div>'
            self._page(p.get("title") or "Page", meta + f'<div class="content">{self.rw(body, path)}</div>', path)
            rows.append([H.link(path, p.get("title") or p["url"], idx), esc(fmt_date(p.get("updated_at")))])
        body = H.table(["Page", "Updated"], rows) if rows else '<p class="muted">No pages.</p>'
        self._page("Pages", body, idx)

    # -------------------------------------------------------- assignments
    def _status_tags(self, sub: Optional[dict]) -> str:
        if not sub:
            return ""
        tags = []
        if sub.get("excused"):
            tags.append('<span class="tag ok">excused</span>')
        if sub.get("late"):
            tags.append('<span class="tag late">late</span>')
        if sub.get("missing"):
            tags.append('<span class="tag missing">missing</span>')
        ws = sub.get("workflow_state")
        if ws == "graded":
            tags.append('<span class="tag ok">graded</span>')
        elif ws in ("submitted", "pending_review"):
            tags.append(f'<span class="tag">{esc(ws.replace("_", " "))}</span>')
        return "".join(tags)

    @staticmethod
    def _score(sub: Optional[dict], pts: Any) -> str:
        if not sub or sub.get("score") is None:
            return f"– / {pts if pts is not None else '–'}"
        s = sub["score"]
        s = int(s) if float(s).is_integer() else round(s, 2)
        return f"{s} / {pts if pts is not None else '–'}"

    def render_assignments(self) -> None:
        idx = self.dir / "assignments" / "index.html"
        groups = {g["id"]: g for g in self.assignment_groups}
        by_group: dict[Any, list[dict]] = {}
        for a in self.assignments:
            by_group.setdefault(a.get("assignment_group_id"), []).append(a)
            self._render_assignment(a)
        parts = []
        order = sorted(by_group, key=lambda gid: groups.get(gid, {}).get("position", 999))
        for gid in order:
            g = groups.get(gid, {})
            w = f" ({g['group_weight']}%)" if g.get("group_weight") else ""
            rows = []
            for a in by_group[gid]:
                sub = self.submissions.get(int(a["id"]))
                rows.append([
                    H.link(self.assignment_paths[int(a["id"])], a.get("name") or "Assignment", idx),
                    esc(fmt_date(a.get("due_at"))),
                    esc(self._score(sub, a.get("points_possible"))),
                    self._status_tags(sub),
                ])
            parts.append(f"<h2>{esc(g.get('name') or 'Assignments')}{esc(w)}</h2>" + H.table(["Assignment", "Due", "Score", "Status"], rows, [2]))
        self._page("Assignments", "".join(parts) or '<p class="muted">No assignments.</p>', idx)

    def _render_assignment(self, a: dict) -> None:
        aid = int(a["id"])
        cur = self.assignment_paths[aid]
        sub = self.submissions.get(aid)
        details = [
            ("Due", fmt_date(a.get("due_at"))), ("Available from", fmt_date(a.get("unlock_at"))),
            ("Until", fmt_date(a.get("lock_at"))), ("Points", a.get("points_possible")),
            ("Submission types", ", ".join(a.get("submission_types") or [])),
            ("Allowed attempts", None if a.get("allowed_attempts") in (None, -1) else a.get("allowed_attempts")),
            ("Allowed extensions", ", ".join(a.get("allowed_extensions") or [])),
        ]
        rows = [[esc(k), esc(str(v))] for k, v in details if v not in (None, "", [])]
        body = [f'<div class="meta">{self._status_tags(sub)}</div>', H.table(["", ""], rows)]
        if a.get("quiz_id") and int(a["quiz_id"]) in self.quiz_paths:
            body.append(f'<p>Quiz: {H.link(self.quiz_paths[int(a["quiz_id"])], "view quiz details", cur)}</p>')
        if a.get("is_quiz_lti_assignment") or "external_tool" in (a.get("submission_types") or []):
            body.append('<p class="muted">This is an external-tool assignment (e.g. New Quizzes, Gradescope); its content lives in that tool.</p>')
        if a.get("lock_explanation") and not a.get("description"):
            body.append(f'<div class="card muted">{a["lock_explanation"]}</div>')
        body.append(f'<h2>Description</h2><div class="content">{self.rw(a.get("description"), cur) or "<p class=muted>No description.</p>"}</div>')
        stats = a.get("score_statistics")
        if stats:
            body.append(f'<p class="muted">Class statistics — mean {stats.get("mean")}, high {stats.get("max")}, low {stats.get("min")}</p>')
        if a.get("rubric"):
            body.append("<h2>Rubric</h2>" + self._rubric_html(a["rubric"], (sub or {}).get("rubric_assessment") or {}))
        if sub:
            body.append(self._submission_html(a, sub, cur))
        self._page(a.get("name") or "Assignment", "".join(body), cur)

    @staticmethod
    def _rubric_html(rubric: list[dict], assess: dict) -> str:
        rows = []
        for crit in rubric:
            a = assess.get(crit.get("id")) or {}
            ratings = []
            for r in crit.get("ratings") or []:
                chosen = r.get("id") and r.get("id") == a.get("rating_id")
                txt = f"{esc(r.get('description') or '')} ({r.get('points')})"
                ratings.append(f"<b>✔ {txt}</b>" if chosen else txt)
            desc = f"<b>{esc(crit.get('description') or '')}</b>"
            if crit.get("long_description"):
                desc += f"<br><span class=muted>{esc(crit['long_description'])}</span>"
            comment = f"<br><i>{esc(a['comments'])}</i>" if a.get("comments") else ""
            pts = "" if a.get("points") is None else a["points"]
            rows.append([desc, "<br>".join(ratings), f"{pts} / {crit.get('points')}{comment}"])
        return H.table(["Criterion", "Ratings", "Your score"], rows)

    def _submission_html(self, a: dict, sub: dict, cur: Path) -> str:
        out = ["<h2>Your submission</h2>"]
        grade = sub.get("grade")
        out.append(f'<div class="card"><b>Score:</b> {esc(self._score(sub, a.get("points_possible")))}'
                   + (f" &nbsp; <b>Grade:</b> {esc(str(grade))}" if grade not in (None, "") else "")
                   + (f" &nbsp; <b>Graded:</b> {esc(fmt_date(sub.get('graded_at')))}" if sub.get("graded_at") else "")
                   + (f" &nbsp; {self._status_tags(sub)}") + "</div>")
        base = cur.parent / "submission"
        attempts = self._attempts(sub)
        if not attempts:
            out.append('<p class="muted">Nothing submitted.</p>')
        for att in reversed(attempts):
            n = att.get("attempt") or 1
            items = [f"<b>Attempt {n}</b> — submitted {esc(fmt_date(att.get('submitted_at')))}"]
            if att.get("late"):
                items.append(' <span class="tag late">late</span>')
            if att.get("score") is not None:
                items.append(f" · score {esc(str(att.get('score')))}")
            files = []
            for f in att.get("attachments") or []:
                p = self.files.get(int(f["id"])) if f.get("id") else None
                files.append(H.link(p if p and p.exists() else None, f.get("display_name") or "file", cur)
                             + f' <span class="muted">{human_size(f.get("size"))}</span>')
            if files:
                items.append("<ul>" + "".join(f"<li>{x}</li>" for x in files) + "</ul>")
            if att.get("body"):
                tpath = base / f"attempt {n}" / "text_entry.html"
                self._page(f"{a.get('name')} — attempt {n} (text entry)", f'<div class="content">{self.rw(att["body"], tpath)}</div>', tpath)
                items.append(f'<div class="card content">{self.rw(att["body"], cur)}</div>')
            if att.get("url"):
                items.append(f'<p>URL: <a href="{esc(att["url"])}">{esc(att["url"])}</a></p>')
            mdir = base / f"attempt {n}"
            if att.get("media_comment") and mdir.exists():
                for v in mdir.glob("*.*"):
                    if v.suffix.lower() in H.VIDEO_EXT | H.AUDIO_EXT:
                        items.append(f'<video controls preload="metadata" src="{rel(v, cur.parent)}"></video>')
            out.append(f'<div class="card">{"".join(items)}</div>')
        comments = sub.get("submission_comments") or []
        if comments:
            out.append("<h2>Comments</h2>")
            for com in comments:
                files = []
                for f in com.get("attachments") or []:
                    p = self.files.get(int(f["id"])) if f.get("id") else None
                    files.append(H.link(p if p and p.exists() else None, f.get("display_name") or "file", cur))
                media = ""
                if com.get("media_comment"):
                    for v in (base / "comments").glob(f"media comment {com.get('id')}.*"):
                        media = f'<video controls preload="metadata" src="{rel(v, cur.parent)}"></video>'
                out.append(
                    f'<div class="entry"><span class="who">{esc(com.get("author_name") or "")}</span>'
                    f'<span class="when">{esc(fmt_date(com.get("created_at")))}</span>'
                    f'<div>{esc(com.get("comment") or "").replace(chr(10), "<br>")}</div>'
                    + (" · ".join(files)) + media + "</div>")
        return "".join(out)

    # ------------------------------------------------------------ quizzes
    def render_quizzes(self) -> None:
        idx = self.dir / "quizzes" / "index.html"
        rows = []
        for q in self.quizzes:
            qid = int(q["id"])
            cur = self.quiz_paths[qid]
            subs = self.quiz_subs.get(qid, [])
            details = [("Type", q.get("quiz_type")), ("Points", q.get("points_possible")), ("Due", fmt_date(q.get("due_at"))),
                       ("Time limit", f"{q['time_limit']} min" if q.get("time_limit") else None),
                       ("Allowed attempts", q.get("allowed_attempts")), ("Questions", q.get("question_count"))]
            body = [H.table(["", ""], [[esc(k), esc(str(v))] for k, v in details if v not in (None, "")])]
            if q.get("assignment_id") and int(q["assignment_id"]) in self.assignment_paths:
                body.append(f'<p>Grades & feedback: {H.link(self.assignment_paths[int(q["assignment_id"])], "assignment page", cur)}</p>')
            body.append(f'<h2>Instructions</h2><div class="content">{self.rw(q.get("description"), cur)}</div>')
            if subs:
                body.append("<h2>Your attempts</h2>" + H.table(
                    ["Attempt", "Score", "Kept score", "Time spent", "Finished"],
                    [[esc(str(s.get("attempt"))), esc(f"{s.get('score')} / {s.get('quiz_points_possible')}"),
                      esc(str(s.get("kept_score"))), esc(f"{round((s.get('time_spent') or 0) / 60)} min"),
                      esc(fmt_date(s.get("finished_at")))] for s in subs], [1, 2]))
            qs = self.quiz_questions.get(qid)
            if qs:
                body.append("<h2>Questions</h2>")
                for i, qq in enumerate(sorted(qs, key=lambda x: x.get("position") or 0), 1):
                    answers = qq.get("answers") or []
                    alist = "".join(
                        f"<li>{'✔ ' if (ans.get('weight') or 0) > 0 else ''}{ans.get('html') or esc(ans.get('text') or '')}</li>"
                        for ans in answers)
                    body.append(f'<div class="card"><b>Q{i}. {esc(qq.get("question_name") or "")}</b> '
                                f'<span class="muted">({qq.get("points_possible")} pts)</span>'
                                f'<div class="content">{self.rw(qq.get("question_text"), cur)}</div><ul>{alist}</ul></div>')
            else:
                body.append('<p class="muted">Canvas does not expose question content to students for this quiz.</p>')
            self._page(q.get("title") or "Quiz", "".join(body), cur)
            best = max((s.get("kept_score") or s.get("score") or 0 for s in subs), default=None)
            rows.append([H.link(cur, q.get("title") or "Quiz", idx), esc(fmt_date(q.get("due_at"))),
                         esc(f"{best} / {q.get('points_possible')}" if best is not None else f"– / {q.get('points_possible')}")])
        self._page("Quizzes", H.table(["Quiz", "Due", "Score"], rows, [2]) if rows else '<p class="muted">No quizzes.</p>', idx)

    # -------------------------------------------------------- discussions
    def _entries_html(self, entries: list[dict], people: dict, cur: Path) -> str:
        out = []
        for e in entries:
            if e.get("deleted"):
                out.append('<div class="entry muted">(deleted)</div>')
                continue
            atts = []
            for att in ([e["attachment"]] if e.get("attachment") else []) + (e.get("attachments") or []):
                p = self.files.get(int(att["id"])) if att.get("id") else None
                atts.append(H.link(p if p and p.exists() else None, att.get("display_name") or "attachment", cur))
            who = people.get(e.get("user_id"), {}).get("display_name") or e.get("user_name") or "Unknown"
            out.append(
                f'<div class="entry"><span class="who">{esc(who)}</span><span class="when">{esc(fmt_date(e.get("created_at")))}</span>'
                f'<div class="content">{self.rw(e.get("message"), cur)}</div>{" · ".join(atts)}'
                f'{self._entries_html(e.get("replies") or [], people, cur)}</div>')
        return "".join(out)

    def _render_topic(self, t: dict) -> None:
        cur = self.discussion_paths[int(t["id"])]
        view = self.discussion_views.get(int(t["id"]), {})
        people = {p["id"]: p for p in view.get("participants") or []}
        author = (t.get("author") or {}).get("display_name") or t.get("user_name") or ""
        atts = []
        for att in t.get("attachments") or []:
            p = self.files.get(int(att["id"])) if att.get("id") else None
            atts.append(H.link(p if p and p.exists() else None, att.get("display_name") or "attachment", cur))
        body = [f'<div class="meta">{esc(author)} · {esc(fmt_date(t.get("posted_at") or t.get("created_at")))}</div>',
                f'<div class="content card">{self.rw(t.get("message"), cur)}</div>']
        if atts:
            body.append("<p>Attachments: " + " · ".join(atts) + "</p>")
        entries = view.get("view") or []
        if entries:
            body.append(f"<h2>Replies</h2>{self._entries_html(entries, people, cur)}")
        elif t.get("require_initial_post") and not view:
            body.append('<p class="muted">Replies were hidden (post-first discussion).</p>')
        if t.get("assignment_id") and int(t["assignment_id"]) in self.assignment_paths:
            body.append(f'<p>Graded discussion: {H.link(self.assignment_paths[int(t["assignment_id"])], "assignment & grade", cur)}</p>')
        self._page(t.get("title") or "Discussion", "".join(body), cur)

    def render_discussions(self) -> None:
        for kind, topics, folder in (("Discussions", self.discussions, "discussions"),
                                     ("Announcements", self.announcements, "announcements")):
            idx = self.dir / folder / "index.html"
            rows = []
            for t in sorted(topics, key=lambda x: x.get("posted_at") or x.get("created_at") or "", reverse=True):
                self._render_topic(t)
                rows.append([H.link(self.discussion_paths[int(t["id"])], t.get("title") or "Untitled", idx),
                             esc(fmt_date(t.get("posted_at") or t.get("created_at"))),
                             esc(str(t.get("discussion_subentry_count") or 0)) if kind == "Discussions" else
                             esc((t.get("author") or {}).get("display_name") or "")])
            hdr = ["Topic", "Posted", "Replies" if kind == "Discussions" else "Author"]
            self._page(kind, H.table(hdr, rows) if rows else f'<p class="muted">No {kind.lower()}.</p>', idx)

    # ------------------------------------------------------------ modules
    def render_modules(self) -> None:
        cur = self.dir / "modules.html"
        parts = []
        for m in sorted(self.modules, key=lambda x: x.get("position") or 0):
            lis = []
            for it in m.get("items") or []:
                t = it.get("type")
                indent = int(it.get("indent") or 0) * 20
                title = it.get("title") or ""
                if t == "SubHeader":
                    lis.append(f'<li style="margin-left:{indent}px"><b>{esc(title)}</b></li>')
                    continue
                target = self.module_item_targets.get(int(it["id"]))
                if target:
                    a = H.link(target, title, cur)
                elif t == "ExternalUrl" and it.get("external_url"):
                    a = f'<a href="{esc(it["external_url"])}">{esc(title)}</a> <span class="muted">↗</span>'
                else:
                    a = esc(title) + ' <span class="muted">(not archived)</span>'
                cd = it.get("content_details") or {}
                extra = []
                if cd.get("due_at"):
                    extra.append("due " + fmt_date(cd["due_at"]))
                if cd.get("points_possible") is not None:
                    extra.append(f"{cd['points_possible']} pts")
                lis.append(f'<li style="margin-left:{indent}px"><span class="tag">{esc(t or "")}</span>{a}'
                           f' <span class="muted">{esc(" · ".join(extra))}</span></li>')
            state = f' <span class="tag">{esc(m["state"])}</span>' if m.get("state") in ("locked",) else ""
            parts.append(f'<div class="card"><h2 style="margin-top:0">{esc(m.get("name") or "Module")}{state}</h2>'
                         f'<ul class="tree">{"".join(lis)}</ul></div>')
        self._page("Modules", "".join(parts) or '<p class="muted">No modules.</p>', cur)

    # ------------------------------------------------------------- grades
    def render_grades(self) -> None:
        cur = self.dir / "grades.html"
        g = self.enrollment.get("grades") or {}
        groups = {gr["id"]: gr for gr in self.assignment_groups}
        rows, csv_rows = [], []
        for a in sorted(self.assignments, key=lambda x: (groups.get(x.get("assignment_group_id"), {}).get("position", 999), x.get("due_at") or "")):
            sub = self.submissions.get(int(a["id"])) or {}
            st = a.get("score_statistics") or {}
            gname = groups.get(a.get("assignment_group_id"), {}).get("name", "")
            rows.append([H.link(self.assignment_paths.get(int(a["id"])), a.get("name") or "", cur), esc(gname),
                         esc(fmt_date(a.get("due_at"))), esc(self._score(sub, a.get("points_possible"))),
                         esc(str(sub.get("grade") or "")), self._status_tags(sub),
                         esc(" / ".join(str(st.get(k, "")) for k in ("mean", "max", "min")) if st else "")])
            csv_rows.append([gname, a.get("name"), a.get("due_at") or "", a.get("points_possible"), sub.get("score"),
                             sub.get("grade"), "excused" if sub.get("excused") else "late" if sub.get("late") else
                             "missing" if sub.get("missing") else sub.get("workflow_state") or "",
                             sub.get("submitted_at") or "", st.get("mean", ""), st.get("max", ""), st.get("min", "")])
        summary = []
        for label, key in (("Current score", "current_score"), ("Current grade", "current_grade"),
                           ("Final score", "final_score"), ("Final grade", "final_grade")):
            if g.get(key) not in (None, ""):
                summary.append(f"<b>{label}:</b> {esc(str(g[key]))}{'%' if 'score' in key else ''}")
        weights = [f"{esc(gr.get('name'))}: {gr.get('group_weight')}%" for gr in self.assignment_groups if gr.get("group_weight")]
        body = f'<div class="card">{" &nbsp; ".join(summary) or "No overall grade available."}</div>'
        if weights and self.course.get("apply_assignment_group_weights"):
            body += f'<p class="muted">Weights — {" · ".join(weights)}</p>'
        body += H.table(["Assignment", "Group", "Due", "Score", "Grade", "Status", "Class mean / high / low"], rows, [3])
        body += '<p><a href="grades.csv">Download as CSV</a></p>'
        self._page("Grades", body, cur)
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(["group", "assignment", "due_at", "points_possible", "score", "grade", "status", "submitted_at",
                    "class_mean", "class_high", "class_low"])
        w.writerows(csv_rows)
        if g:
            w.writerow([])
            w.writerow(["TOTAL", "", "", "", g.get("current_score"), g.get("current_grade"), "", "", "", "", ""])
        write_text(self.dir / "grades.csv", buf.getvalue())

    # -------------------------------------------------------------- files
    def render_files(self) -> None:
        files_dir = self.dir / "files"
        cur = files_dir / "index.html"

        def tree(d: Path) -> str:
            if not d.exists():
                return ""
            items = []
            for p in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
                if p in (cur, cur.with_suffix(".pdf")) or p.name.endswith((".part", ".key", ".tmp")):
                    continue
                if p.is_dir():
                    items.append(f"<li>📁 <b>{esc(p.name)}</b>{tree(p)}</li>")
                else:
                    items.append(f'<li>{H.link(p, p.name, cur)} <span class="muted">{human_size(p.stat().st_size)}</span></li>')
            return f'<ul class="tree">{"".join(items)}</ul>'

        t = tree(files_dir)
        self._page("Files", t if "<li>" in t else '<p class="muted">No files.</p>', cur)

    # -------------------------------------------------------------- media
    def render_media(self) -> None:
        cur = self.dir / "media" / "index.html"
        if "media/index.html" not in self.nav_present:
            return

        def card(title: str, path: Optional[Path], desc: str = "", extra: str = "", entry: Optional[dict] = None) -> str:
            entry = entry or {}
            if path and path.suffix.lower() in H.VIDEO_EXT:
                tracks = "".join(f'<track kind="subtitles" src="{rel(v, cur.parent)}" label="{esc(v.stem[len(path.stem):].strip(". ") or "Captions")}">'
                                 for v in sorted(path.parent.glob(glob_escape(path.stem) + "*.vtt")))
                player = f'<video controls preload="none" src="{rel(path, cur.parent)}">{tracks}</video>'
            elif path and path.suffix.lower() in H.AUDIO_EXT:
                player = f'<audio controls preload="none" src="{rel(path, cur.parent)}"></audio>'
            elif path:
                player = H.link(path, path.name, cur)
            else:
                why = esc(entry.get("error") or "download failed")
                link = f' <a href="{esc(entry["url"])}">Watch online</a>' if entry.get("url") else ""
                player = f'<p class="muted">Not downloaded ({why}; tried again on the next run).{link}</p>'
            return (f'<div class="card"><b>{esc(title)}</b> <span class="muted">{esc(extra)}</span>'
                    f'{player}<div class="muted">{esc(desc)}</div>'
                    + (f'<div><a href="{rel(path, cur.parent)}">Open file</a></div>' if path else "") + "</div>")

        parts = []
        if self.gallery:
            cards = []
            for e, p in self.gallery:
                dur = e.get("duration")
                extra = " · ".join(x for x in [fmt_date(_ts(e.get("createdAt"))), f"{dur // 60}:{dur % 60:02d}" if isinstance(dur, int) else ""] if x)
                cards.append(card(e.get("name") or e.get("id"), p, e.get("description") or "", extra, entry=e))
            parts.append(f"<h2>Media Gallery</h2><div class=grid>{''.join(cards)}</div>")
        embedded = [(eid, p) for eid, p in self.kaltura_paths.items() if p.parent.name == "embedded"]
        if embedded:
            parts.append("<h2>Videos embedded in course content</h2><div class=grid>"
                         + "".join(card(p.stem, p) for _, p in embedded) + "</div>")
        if self.media_object_paths:
            parts.append("<h2>Canvas media</h2><div class=grid>"
                         + "".join(card(self.media_objects.get(mid, {}).get("title") or p.stem, p) for mid, p in self.media_object_paths.items())
                         + "</div>")
        self._page("Media Gallery", "".join(parts) or '<p class="muted">No media.</p>', cur)

    # ----------------------------------------------------- syllabus / home
    def render_syllabus(self) -> None:
        cur = self.dir / "syllabus.html"
        body = self.course.get("syllabus_body")
        self._page("Syllabus", f'<div class="content">{self.rw(body, cur)}</div>' if body else '<p class="muted">No syllabus content in Canvas.</p>', cur)

    def render_home(self) -> None:
        cur = self.dir / "index.html"
        c = self.course
        teachers = ", ".join(t.get("display_name", "") for t in c.get("teachers") or [])
        g = self.enrollment.get("grades") or {}
        grade = " · ".join(str(x) for x in (g.get("final_grade") or g.get("current_grade"),
                                           f"{g.get('final_score') or g.get('current_score')}%" if (g.get("final_score") or g.get("current_score")) is not None else None) if x)
        info = [("Course code", c.get("course_code")), ("Term", term_name(c)), ("Instructors", teachers),
                ("Dates", " – ".join(x[:10] for x in (c.get("start_at"), c.get("end_at")) if x)),
                ("Grade", grade), ("Canvas ID", c.get("id")),
                ("Archived", fmt_date(__import__("datetime").datetime.now().astimezone().isoformat()))]
        body = [H.table(["", ""], [[esc(k), esc(str(v))] for k, v in info if v])]
        quick = [(t, lbl) for t, lbl in H.NAV_ITEMS[1:] if t in self.nav_present]
        body.append('<div class="grid">' + "".join(
            f'<div class="card">{H.link(self.dir / t, lbl, cur)}</div>' for t, lbl in quick) + "</div>")
        if self.announcements:
            recent = sorted(self.announcements, key=lambda x: x.get("posted_at") or "", reverse=True)[:5]
            body.append("<h2>Recent announcements</h2><ul>" + "".join(
                f'<li>{H.link(self.discussion_paths[int(t["id"])], t.get("title") or "", cur)} '
                f'<span class="muted">{esc(fmt_date(t.get("posted_at")))}</span></li>' for t in recent) + "</ul>")
        front = self.page_paths.get("__front__")
        if front:
            fp = next((p for p in self.pages if p.get("front_page")), None)
            if fp:
                body.append(f'<h2>{esc(fp.get("title") or "Front page")}</h2><div class="content">{self.rw(fp.get("body"), cur)}</div>')
        problems, infos = list(dict.fromkeys(self.notes)), list(dict.fromkeys(self.info_notes))
        if problems or infos:
            body.append("<h2>Archive notes</h2>")
        if problems:
            body.append(f"<details open><summary>{len(problems)} item(s) could not be downloaded "
                        "(tried again on the next run)</summary><ul>"
                        + "".join(f"<li>{esc(n)}</li>" for n in problems) + "</ul></details>")
        if infos:
            body.append(f"<details><summary>{len(infos)} informational note(s)</summary><ul>"
                        + "".join(f"<li>{esc(n)}</li>" for n in infos) + "</ul></details>")
        self._page(self.title, "".join(body), cur)
        write_json(self.data_dir / "archive_notes.json", {"problems": problems, "info": infos})


def _ts(v: Any) -> Optional[str]:
    """Kaltura uses unix timestamps."""
    if isinstance(v, (int, float)) and v > 0:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
    return v if isinstance(v, str) else None
