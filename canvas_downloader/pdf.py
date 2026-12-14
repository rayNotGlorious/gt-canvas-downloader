"""Convert the generated HTML pages to standalone PDFs (headless Chromium via Playwright).

Links inside the PDFs are rewritten to be *relative*, and links between pages are
retargeted to the sibling .pdf, so the archive keeps working when moved and can be
browsed with nothing but a PDF viewer.
"""
from __future__ import annotations

import os
import queue
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote, unquote, urlparse

from .utils import log

PRINT_JS = """
() => {
  document.querySelectorAll('details').forEach(d => d.open = true);
  document.querySelectorAll('video,audio').forEach(v => {
    const src = v.getAttribute('src') || (v.querySelector('source')||{}).src;
    if (!src || v.dataset.printed) return;
    v.dataset.printed = 1;
    const a = document.createElement('a'); a.href = src;
    a.textContent = '▶ ' + decodeURIComponent(src.split('/').pop());
    const p = document.createElement('p'); p.appendChild(a);
    v.replaceWith(p);
  });
}
"""


class PdfRenderer:
    """One headless Chromium page. Playwright's sync API is bound to the thread that started it."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._page = None
        self.available = True

    def __enter__(self) -> "PdfRenderer":
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch()
            ctx = self._browser.new_context()
            # Only local files: no network access while printing.
            ctx.route("**/*", lambda route: route.continue_() if route.request.url.startswith("file:") else route.abort())
            self._page = ctx.new_page()
        except Exception as e:  # playwright missing or browser not installed
            log.warning("PDF export disabled (%s). Run: python -m playwright install chromium", e)
            self.available = False
        return self

    def __exit__(self, *exc) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass

    def render(self, html_path: Path, pdf_path: Optional[Path] = None, force: bool = False) -> Optional[Path]:
        if not self.available:
            return None
        pdf_path = pdf_path or html_path.with_suffix(".pdf")
        if not force and pdf_path.exists() and pdf_path.stat().st_mtime >= html_path.stat().st_mtime:
            return pdf_path
        try:
            page = self._page
            try:
                page.goto(html_path.resolve().as_uri(), wait_until="load", timeout=30000)
            except Exception:
                page.goto(html_path.resolve().as_uri(), wait_until="domcontentloaded", timeout=30000)
            page.evaluate(PRINT_JS)
            page.emulate_media(media="print")
            tmp = pdf_path.with_name(pdf_path.name + ".part")
            page.pdf(path=str(tmp), format="Letter", print_background=True,
                     margin={"top": "0.6in", "bottom": "0.6in", "left": "0.6in", "right": "0.6in"})
            relativize_links(tmp, pdf_path.parent)
            tmp.replace(pdf_path)
            return pdf_path
        except Exception as e:
            log.warning("  ! PDF failed for %s: %s", html_path.name, e)
            return None

    def render_many(self, paths: Iterable[Path]) -> int:
        from . import progress

        paths = list(paths)
        n = 0
        with progress.bar("  PDFs", total=len(paths), unit="pdf") as pbar:
            for p in paths:
                if self.render(p):
                    n += 1
                pbar.update(1)
        return n



class PdfPool:
    """Renders PDFs in background threads (each with its own PdfRenderer).

    submit() returns immediately with a Future for the number of PDFs written, so
    courses keep downloading while their pages are printed. Leaving the `with`
    block waits for the queue to drain (showing a progress bar).
    """

    def __init__(self, workers: int = 1) -> None:
        self.workers = max(1, workers)
        self.q: "queue.Queue[Optional[tuple]]" = queue.Queue()
        self.threads: list[threading.Thread] = []
        self.available = True
        self._ready = threading.Barrier(self.workers + 1)
        self._ok: list[bool] = []

    def __enter__(self) -> "PdfPool":
        from . import progress

        progress.S.pdf_workers = self.workers
        for i in range(self.workers):
            t = threading.Thread(target=self._worker, name=f"pdf-{i}", daemon=True)
            t.start()
            self.threads.append(t)
        self._ready.wait()
        self.available = any(self._ok)
        return self

    def _worker(self) -> None:
        from . import progress

        with PdfRenderer() as r:
            self._ok.append(r.available)
            self._ready.wait()
            while True:
                job = self.q.get()
                if job is None:
                    break
                path, force, done = job
                t0 = time.monotonic()
                try:
                    out = r.render(path, force=force)
                except Exception as e:  # never kill the worker
                    log.warning("  ! PDF failed for %s: %s", path.name, e)
                    out = None
                progress.pdf_finished(time.monotonic() - t0)
                done(out is not None)

    def submit(self, paths: Iterable[Path], force: bool = False) -> "Future[int]":
        from . import progress

        paths = list(paths)
        fut: "Future[int]" = Future()
        if not self.available or not paths:
            fut.set_result(0)
            return fut
        state = {"left": len(paths), "ok": 0}
        lock = threading.Lock()

        def done(ok: bool) -> None:
            with lock:
                state["left"] -= 1
                state["ok"] += int(ok)
                finished = state["left"] == 0
            if finished:
                fut.set_result(state["ok"])

        progress.pdf_queued(len(paths))
        for p in paths:
            self.q.put((p, force, done))
        return fut

    def render(self, path: Path, force: bool = False) -> bool:
        """Render one file and wait for it."""
        return bool(self.submit([path], force=force).result())

    def render_many(self, paths: Iterable[Path]) -> int:
        return self.submit(paths).result()

    def __exit__(self, *exc) -> None:
        from . import progress

        if exc[0] is None and progress.S.pdf_pending > 0:
            with progress.bar("Finishing PDFs", total=progress.S.pdf_pending, unit="pdf") as pbar:
                start = progress.S.pdf_done
                while progress.S.pdf_pending > 0:
                    time.sleep(0.3)
                    pbar.n = progress.S.pdf_done - start
                    pbar.refresh()
        elif exc[0] is not None:  # interrupted: drop what's queued
            try:
                while True:
                    self.q.get_nowait()
            except queue.Empty:
                pass
        for _ in self.threads:
            self.q.put(None)
        for t in self.threads:
            t.join(timeout=60)


def relativize_links(pdf_file: Path, pdf_dir: Path) -> None:
    """Rewrite file:// links: local .html → sibling .pdf (GoToR), everything else → relative URI."""
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import ArrayObject, BooleanObject, DictionaryObject, NameObject, NumberObject, TextStringObject
    except ImportError:
        return
    reader = PdfReader(str(pdf_file))
    writer = PdfWriter(clone_from=reader)
    changed = False
    for page in writer.pages:
        for annot_ref in page.get("/Annots") or []:
            annot = annot_ref.get_object()
            action = annot.get("/A")
            if not action:
                continue
            action = action.get_object()
            uri = action.get("/URI")
            if not uri or not str(uri).startswith("file:"):
                continue
            target = Path(unquote(urlparse(str(uri)).path))
            if os.name == "nt" and str(target).startswith("\\"):
                target = Path(str(target).lstrip("\\/"))
            if target.suffix.lower() == ".html":
                relpath = os.path.relpath(target.with_suffix(".pdf"), pdf_dir).replace(os.sep, "/")
                annot[NameObject("/A")] = DictionaryObject({
                    NameObject("/S"): NameObject("/GoToR"),
                    NameObject("/F"): TextStringObject(relpath),
                    NameObject("/D"): ArrayObject([NumberObject(0), NameObject("/Fit")]),
                    NameObject("/NewWindow"): BooleanObject(False),
                })
            else:
                relpath = os.path.relpath(target, pdf_dir).replace(os.sep, "/")
                action[NameObject("/URI")] = TextStringObject(quote(relpath, safe="/._-()~"))
            changed = True
    if changed:
        with open(pdf_file, "wb") as f:
            writer.write(f)
