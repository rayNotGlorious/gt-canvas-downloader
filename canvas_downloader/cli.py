"""Command-line entry point: python -m canvas_downloader [options]"""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import __version__
from . import html_render as H
from . import progress, throttle
from .auth import LoginError, browser_login, clear_session, load_session, save_session
from .canvas_api import Canvas, CanvasError
from .config import Config
from .course import CourseArchiver, course_title, term_name
from .gradescope import Gradescope, GradescopeError, match_canvas_course
from .pdf import PdfPool
from .utils import fmt_date, log, read_json, redact, safe_name, write_json, write_text

ARCHIVE_README = """CANVAS ARCHIVE
==============

Everything here is in ordinary file formats - no special software needed.

  index.pdf / index.html     List of all courses (open either one).
  Courses/<Term>/<Course>/   One folder per Canvas course:
      index.pdf|html         Course home (info, grade, links to each section)
      syllabus.pdf           Syllabus
      modules.pdf            Module structure, linking to each item
      pages/                 Every course page as PDF (+ HTML)
      assignments/<name>/    Assignment description, rubric, grade, comments (index.pdf)
          submission/        Exactly what you submitted, per attempt, plus comment attachments
      quizzes/               Quiz details, attempts and scores
      discussions/           Discussion topics with all replies
      announcements/         All announcements
      grades.pdf, grades.csv Grade summary (CSV opens in Excel / Sheets)
      files/                 Course files, original formats, original folder structure
      media/                 Media Gallery + embedded videos (MP4, with .vtt captions)
      gradescope/            Gradescope graded copies, submissions, scores
      _data/                 Raw JSON from the Canvas API (complete metadata)
  Gradescope/                Gradescope courses that could not be matched to a Canvas course

Every PDF has a matching HTML file with the same content; links in both are
relative, so the whole folder can be moved, zipped, or copied to another drive.
"""


def build_course_dirs(courses: list[dict], root: Path) -> list[tuple[dict, Path]]:
    names: dict[Path, int] = {}
    planned = []
    for c in courses:
        d = root / "Courses" / safe_name(term_name(c), 40) / safe_name(course_title(c), 70)
        names[d] = names.get(d, 0) + 1
        planned.append((c, d))
    return [(c, d.with_name(f"{d.name} [{c['id']}]") if names[d] > 1 else d) for c, d in planned]


def course_tag(name: str) -> str:
    """Short label for log lines / status lines, e.g. 'CS-2200-A, B, GR' -> 'CS-2200-A'."""
    t = re.split(r",| - ", (name or "").strip())[0].strip()
    return (t[:18] or "course").rstrip()


def render_root_index(root: Path, pdf: Optional[PdfPool]) -> None:
    """Top-level index built from what is on disk (so partial runs accumulate)."""
    cur = root / "index.html"
    entries = []
    for cj in sorted((root / "Courses").glob("*/*/_data/course.json")):
        c = read_json(cj, {}) or {}
        d = cj.parent.parent
        entries.append((c, d))

    def term_key(item):
        c, _ = item
        return ((c.get("term") or {}).get("start_at") or c.get("start_at") or "", term_name(c))

    parts = []
    by_term: dict[str, list] = {}
    for c, d in sorted(entries, key=term_key, reverse=True):
        by_term.setdefault(term_name(c), []).append((c, d))
    for term, items in by_term.items():
        rows = []
        for c, d in sorted(items, key=lambda x: course_title(x[0])):
            pdf_link = f' <span class="muted">(<a href="{H.rel(d / "index.pdf", root)}">PDF</a>)</span>' if (d / "index.pdf").exists() else ""
            gs = " · " + H.link(d / "gradescope" / "index.html", "Gradescope", cur) if (d / "gradescope" / "index.html").exists() else ""
            rows.append([H.link(d / "index.html", course_title(c), cur) + pdf_link + gs])
        parts.append(f"<h2>{H.esc(term)}</h2>" + H.table(["Course"], rows))
    orphans = sorted((root / "Gradescope").glob("*/*/index.html"))
    if orphans:
        parts.append("<h2>Gradescope (not matched to a Canvas course)</h2><ul>" + "".join(
            f"<li>{H.link(p, p.parent.parent.name + ' / ' + p.parent.name, cur)}</li>" for p in orphans) + "</ul>")
    body = f'<p class="meta">Last updated {H.esc(fmt_date(datetime.now().astimezone().isoformat()))}</p>' + "".join(parts)
    write_text(cur, H.page("Canvas archive", body, cur_file=cur))
    write_text(root / "README.txt", ARCHIVE_README)
    if pdf:
        pdf.render(cur, force=True)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="canvas-downloader",
        description="Archive all your Canvas (and Gradescope) courses for offline viewing.",
        epilog="Run with no options to log in through a browser window and archive everything. "
               "Re-running is safe: finished downloads are skipped and failed ones retried.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("-o", "--output", type=Path, help="Archive folder (default: $OUTPUT_DIR or ./CanvasArchive)")
    ap.add_argument("--env", type=Path, default=Path(".env"), help="Path to .env file with credentials")
    ap.add_argument("-c", "--course", action="append", default=[], help="Only these Canvas course IDs (repeatable)")
    ap.add_argument("-t", "--term", help="Only courses whose term name contains this text, e.g. 'Fall 2024'")
    ap.add_argument("--list", action="store_true", help="List courses and exit")
    ap.add_argument("--skip", default="", help="Comma-separated sections to skip: files,pages,assignments,quizzes,discussions,modules,grades,media")
    ap.add_argument("--no-gradescope", action="store_true", help="Skip Gradescope")
    ap.add_argument("--gradescope-only", action="store_true", help="Only download Gradescope")
    ap.add_argument("--no-pdf", action="store_true", help="Don't create PDF versions of pages")
    ap.add_argument("--browser-login", action="store_true",
                    help="Log in through a browser window (automatic when no CANVAS_TOKEN/CANVAS_COOKIE is set)")
    ap.add_argument("-w", "--workers", type=int, metavar="N",
                    help="Max file downloads at once, all courses together (default 32; adapts below this)")
    ap.add_argument("--parallel-courses", type=int, metavar="N",
                    help="Courses processed at the same time (default 5; 1 = one after another)")
    ap.add_argument("--parallel-videos", type=int, metavar="N",
                    help="Max video downloads at once, all courses together (default 8; adapts below this)")
    ap.add_argument("--fixed-parallel", action="store_true",
                    help="Always use the maximums above instead of adapting to server responses")
    ap.add_argument("--no-progress", action="store_true", help="Plain log lines instead of progress bars")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    cfg = Config.from_env(args.env)
    if args.output:
        cfg.output_dir = args.output
    if args.workers:
        cfg.workers = args.workers
    if args.parallel_courses:
        cfg.parallel_courses = args.parallel_courses
    if args.parallel_videos:
        cfg.parallel_videos = args.parallel_videos
    cfg.parallel_courses = max(1, cfg.parallel_courses)
    cfg.fixed_parallel = cfg.fixed_parallel or args.fixed_parallel
    throttle.configure(max_files=cfg.workers, max_videos=cfg.parallel_videos, fixed=cfg.fixed_parallel)
    cfg.skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    root = cfg.output_dir.resolve()

    progress.S.enabled = not args.no_progress
    progress.S.parallel = cfg.parallel_courses
    progress.install_log_prefix()
    console = progress.TqdmHandler()  # prints above the progress bars
    console.setFormatter(RedactingFormatter("%(message)s"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[console])
    for noisy in ("urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("pypdf").setLevel(logging.ERROR)  # "Object count exceeds trailer size" etc. are harmless
    if not args.list:
        (root / "_logs").mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(root / "_logs" / f"run-{datetime.now():%Y%m%d-%H%M%S}.log", encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(fh)
        logging.getLogger().setLevel(logging.DEBUG)
        console.setLevel(logging.DEBUG if args.verbose else logging.INFO)

    use_browser = args.browser_login or not (cfg.canvas_token or cfg.canvas_cookie)
    if use_browser:
        want_gs = not args.no_gradescope and not cfg.gradescope_configured
        cached = None if args.browser_login else _cached_session(cfg, want_gs)
        if cached:
            ccookie, gcookie = cached
            log.info("Using the saved login (run with --browser-login to log in again).")
        else:
            try:
                ccookie, gcookie = browser_login(cfg.canvas_url, cfg.gradescope_url if want_gs else None)
            except LoginError as e:
                log.error("Login: %s", e)
                return 1
            save_session(cfg.canvas_url, ccookie, gcookie)
        cfg.canvas_token, cfg.canvas_cookie = "", ccookie or ""
        if gcookie:
            cfg.gradescope_cookie = gcookie
    try:
        canvas = Canvas(cfg.canvas_url, cfg.canvas_token, cfg.canvas_cookie)
        me = canvas.me()
    except CanvasError as e:
        log.error("Canvas: %s", e)
        if use_browser:
            clear_session()
        return 1
    log.info("Signed in to %s as %s (%s)", cfg.canvas_url, me.get("name"),
             "browser session" if canvas.cookie_auth else "access token")

    courses = canvas.all_courses()
    skipped = [c for c in courses if c.get("access_restricted_by_date") or not c.get("name")]
    courses = [c for c in courses if c not in skipped]
    if args.course:
        wanted = {int(x) for x in args.course}
        courses = [c for c in courses if c["id"] in wanted]
    if args.term:
        courses = [c for c in courses if args.term.lower() in term_name(c).lower()]
    planned = build_course_dirs(courses, root)

    if args.list:
        for c, d in sorted(planned, key=lambda x: (term_name(x[0]), course_title(x[0]))):
            print(f"{c['id']:>8}  {term_name(c):<22} {course_title(c)}")
        if skipped:
            print(f"\n{len(skipped)} course(s) are date-restricted by the school and can no longer be accessed.")
        return 0
    log.info("%d course(s) to archive → %s", len(planned), root)
    if skipped:
        log.info("(%d course(s) are date-restricted and cannot be accessed)", len(skipped))
    write_json(root / "_data" / "user.json", me)

    results: list[Optional[tuple[CourseArchiver, str, Optional[Future]]]] = [None] * len(planned)
    fatal: Optional[CanvasError] = None
    pdf_workers = max(1, min(4, (os.cpu_count() or 2) // 2)) if cfg.parallel_courses > 1 else 1
    with PdfPool(pdf_workers) if not args.no_pdf else _NullCtx() as pdf:
        if pdf is not None and not pdf.available:
            pdf = None
        # ---- Gradescope first, so each Canvas course page can link to it.
        if not args.no_gradescope and cfg.gradescope_configured:
            try:
                run_gradescope(cfg, planned, root, pdf, filtered=bool(args.course or args.term))
            except GradescopeError as e:
                log.error("Gradescope: %s", e)
        elif args.gradescope_only:
            log.error("Gradescope is not configured; set GRADESCOPE_COOKIE or GRADESCOPE_EMAIL/PASSWORD.")
            return 1
        elif not args.no_gradescope:
            log.info("(Gradescope not configured – skipping. See README.)")

        if not args.gradescope_only and planned:
            prefetched = prescan_sizes(canvas, planned, skip_files="files" in cfg.skip)
            # Biggest courses first, so a large course doesn't run alone at the end.
            order = sorted(range(len(planned)), reverse=True,
                           key=lambda i: sum(int(f.get("size") or 0) for f in prefetched.get(planned[i][0]["id"]) or []))
            done_count = [0]

            def work(i: int):
                c, d = planned[i]
                ctx = progress.start_course(course_tag(c.get("course_code") or course_title(c)))
                arch = CourseArchiver(canvas, c, d, root, cfg, prefetched_files=prefetched.get(c["id"]))
                status, pdf_fut, err = "ok", None, None
                try:
                    arch.run()
                    if pdf:
                        pdf_fut = pdf.submit(arch.rendered)
                except progress.Aborted:
                    status = "stopped"
                except CanvasError as e:
                    status, err = "stopped", e
                except Exception as e:
                    log.exception("  ! course failed: %s", e)
                    status = "error"
                finally:
                    arch.stats["bytes"] = ctx.bytes
                    progress.end_course(ctx)
                issues = len(set(arch.notes))
                if status == "ok" and issues:
                    status = f"{issues} not downloaded"
                if not err and status != "stopped":
                    done_count[0] += 1
                    log.info("  ✓ done [%d/%d] · overall: %s", done_count[0], len(planned), progress.status_line())
                return i, arch, status, pdf_fut, err

            progress.start_overall(len(planned), cfg.parallel_courses)
            ex = ThreadPoolExecutor(max_workers=cfg.parallel_courses, thread_name_prefix="course")
            futs = [ex.submit(work, i) for i in order]
            try:
                for fut in as_completed(futs):
                    i, arch, status, pdf_fut, err = fut.result()
                    results[i] = (arch, status, pdf_fut)
                    if err and not fatal:
                        fatal = err
                        log.error("\nCanvas: %s", err)
                        progress.abort()  # stop the other courses at their next step
                        for f in futs:
                            f.cancel()
            except KeyboardInterrupt:
                progress.abort()
                for f in futs:
                    f.cancel()
                log.warning("\nInterrupted – stopping (downloaded files are kept; run again to resume)…")
                ex.shutdown(wait=True, cancel_futures=True)
                progress.close_overall()
                raise
            finally:
                ex.shutdown(wait=True, cancel_futures=True)
                progress.close_overall()
        render_root_index(root, pdf)
    # (leaving the `with` waited for the PDF queue)
    rows = []
    for r in results:
        if r is None:
            continue
        arch, status, pdf_fut = r
        if pdf_fut is not None and pdf_fut.done():
            arch.stats["pdfs"] = pdf_fut.result()
        rows.append((arch.title, arch.stats, status))
    print_summary(rows)
    log.info("%s", throttle.report())
    if fatal:
        return 1
    log.info("\nDone. Open %s", root / "index.html")
    return 0


def _cached_session(cfg: Config, want_gs: bool) -> Optional[tuple[str, Optional[str]]]:
    """The saved login cookies, if Canvas (and Gradescope, when wanted) still accept them."""
    ccookie, gcookie = load_session(cfg.canvas_url)
    if not ccookie:
        return None
    try:
        Canvas(cfg.canvas_url, cookie=ccookie).me()
    except CanvasError:
        return None
    if want_gs:
        if not gcookie:
            return None
        probe = Config(gradescope_cookie=gcookie, gradescope_url=cfg.gradescope_url)
        if not Gradescope(probe).cookie_login():
            return None
    return ccookie, gcookie


def prescan_sizes(canvas: Canvas, planned: list[tuple[dict, Path]], skip_files: bool) -> dict[int, list[dict]]:
    """Fetch every course's Files list up front so the overall ETA knows the download size.

    The lists are handed to each CourseArchiver, so this doesn't add API calls overall.
    """
    out: dict[int, list[dict]] = {}
    if skip_files or not planned:
        return out
    log.info("Estimating download size…")
    total = 0
    workers = max(1, progress.S.parallel)
    with progress.top_bar("Scanning courses", total=len(planned), unit="course") as pbar, \
            ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(canvas.list, f"courses/{c['id']}/files"): c["id"] for c, _ in planned}
        for fut in as_completed(futs):
            files = fut.result()
            out[futs[fut]] = files
            total += sum(int(f.get("size") or 0) for f in files)
            pbar.update(1)
    progress.expect(total)
    log.info("  ~%s in course files (videos and submissions are added as they're found)", progress.fmt_bytes(total))
    return out


def print_summary(results: list[tuple[str, dict, str]]) -> None:
    if not results:
        return
    log.info("\nSummary")
    log.info("%-46s %6s %6s %6s %10s  %s", "Course", "Files", "Videos", "PDFs", "New data", "Status")
    tot = {"files": 0, "videos": 0, "pdfs": 0, "bytes": 0, "failed": 0}
    for title, st, status in results:
        for k in tot:
            tot[k] += st.get(k, 0)
        failed = f", {st['failed']} failed" if st.get("failed") else ""
        log.info("%-46s %6d %6d %6d %10s  %s%s", title[:46], st.get("files", 0), st.get("videos", 0),
                 st.get("pdfs", 0), progress.fmt_bytes(st.get("bytes", 0)), status, failed)
    log.info("%-46s %6d %6d %6d %10s  %s", "TOTAL", tot["files"], tot["videos"], tot["pdfs"],
             progress.fmt_bytes(tot["bytes"]), f"{tot['failed']} failed" if tot["failed"] else "")
    log.info("(Files/Videos/PDFs count everything in the archive; 'New data' is what this run downloaded.\n"
             " Anything not downloaded is listed on the course's home page and retried on the next run.)")


def run_gradescope(cfg: Config, planned: list[tuple[dict, Path]], root: Path, pdf: Optional[PdfPool],
                   filtered: bool) -> None:
    gs = Gradescope(cfg)
    gs.login()
    courses = [c for c in gs.courses() if c["role"] == "student"] or gs.courses()
    log.info("Gradescope: %d course(s)", len(courses))
    jobs = []
    for g in courses:
        match = match_canvas_course(g, planned)
        if match:
            c, d = match
            jobs.append((g, d / "gradescope", d, course_title(c)))
        elif not filtered:  # (when the user asked for specific Canvas courses, skip unmatched ones)
            out = root / "Gradescope" / safe_name(g["term"] or "Other", 40) / safe_name(f"{g['shortname']} - {g['name']}".strip(" -"), 70)
            jobs.append((g, out, None, ""))
    if not jobs:
        return

    def one(job) -> None:
        g, out, croot, ctitle = job
        ctx = progress.start_course(course_tag(g["shortname"]), tracked=False)
        try:
            pages = gs.archive_course(g, out, course_root=croot, course_title=ctitle, archive_root=root)
            if pdf:
                pdf.submit(pages)
        except progress.Aborted:
            pass
        except Exception as e:
            log.exception("  ! Gradescope course %s failed: %s", g["shortname"], e)
        finally:
            progress.end_course(ctx)

    progress.open_slots(min(cfg.parallel_courses, len(jobs)))
    try:
        with ThreadPoolExecutor(max_workers=cfg.parallel_courses, thread_name_prefix="gradescope") as ex, \
                progress.top_bar("Gradescope", total=len(jobs), unit="course") as pbar:
            for fut in as_completed([ex.submit(one, j) for j in jobs]):
                fut.result()
                pbar.update(1)
    except KeyboardInterrupt:
        progress.abort()
        raise
    finally:
        progress.close_slots()


class RedactingFormatter(logging.Formatter):
    """Keeps session tokens (Kaltura KS, Canvas verifiers) out of the console and log files."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _NullCtx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    sys.exit(main())
