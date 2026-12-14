"""Terminal progress display and an overall time-remaining estimate.

Display
  * One "Overall" bar (courses done, bytes, ETA).
  * When several courses run at once, one status line per active course under it
    (e.g. "CS-2200-A: files 34/79 › lecture3.pdf 12.0 MB/40.0 MB"); nested bars of
    that course are folded into its line instead of opening new terminal lines.
  * With one course at a time, ordinary nested tqdm bars are used.

ETA model
  remaining = remaining_bytes / download_speed
            + remaining_non_download_work / courses_running_at_once
  (PDFs render in the background; their queue is estimated separately and the
   larger of the two is shown.)
  - remaining_bytes: sizes from a pre-scan of every course's Files list, plus any
    extra downloads (videos, linked files, submissions) added as they are found.
  - download_speed: total bytes / wall-clock time during which any transfer ran.
  - non-download work (API calls, rendering): learned per course from finished
    courses, as course time minus that course's own transfer time.
"""
from __future__ import annotations

import logging
import queue
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from tqdm import tqdm


class Aborted(BaseException):
    """Raised inside worker threads after a fatal error or Ctrl-C elsewhere.

    A BaseException so the per-section `except Exception` handlers don't swallow it.
    """


class CourseCtx:
    """Per-course progress state, bound to the course's threads (see bind())."""

    def __init__(self, tag: str, slot: Optional[tqdm], tracked: bool):
        self.tag = tag
        self.slot = slot
        self.tracked = tracked  # counts toward the overall course total / ETA
        self.owner = threading.get_ident()
        self.started = time.monotonic()
        self.last_mark = self.started
        self.active = 0.0  # seconds during which this course had a transfer running
        self.inflight = 0
        self.bytes = 0
        self.bars: list["_SlotBar"] = []
        self.last_draw = 0.0

    def acc(self, now: float) -> None:
        if self.inflight > 0:
            self.active += now - self.last_mark
        self.last_mark = now


class _State:
    enabled = True
    lock = threading.RLock()
    bytes_done = 0
    bytes_expected = 0
    active = 0.0  # wall-clock seconds during which at least one download was running
    inflight = 0
    last_mark = 0.0
    courses_total = 0
    courses_done = 0
    parallel = 1
    running: set = set()
    overhead: list[float] = []
    overall: Optional[tqdm] = None
    slots: list[tqdm] = []
    free_slots: "queue.Queue[tqdm]" = queue.Queue()
    stop = threading.Event()
    abort = threading.Event()
    # background PDF queue
    pdf_pending = 0
    pdf_queued_total = 0
    pdf_done = 0
    pdf_secs = 0.0
    pdf_workers = 1


S = _State()
_tls = threading.local()


def enabled() -> bool:
    return S.enabled and sys.stdout.isatty()


def _short(s: str, n: int = 34) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ------------------------------------------------------------ thread binding
def current() -> Optional[CourseCtx]:
    return getattr(_tls, "ctx", None)


def bind(fn: Callable, ctx: Optional[CourseCtx] = None) -> Callable:
    """Wrap fn so it runs with the caller's course context (for ThreadPoolExecutor workers)."""
    ctx = ctx or current()

    def run(*a, **kw):
        prev = current()
        _tls.ctx = ctx
        try:
            return fn(*a, **kw)
        finally:
            _tls.ctx = prev

    return run


def check_abort() -> None:
    if S.abort.is_set():
        raise Aborted()


def abort() -> None:
    S.abort.set()


# ------------------------------------------------------------------- bars
class _NullBar:
    n = 0
    total = None

    def update(self, k: float = 1) -> None:
        pass

    def refresh(self) -> None:
        pass

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _SlotBar(_NullBar):
    """A progress 'bar' shown as text inside its course's status line."""

    def __init__(self, ctx: CourseCtx, desc: str, total: Optional[float], unit: str):
        self.ctx, self.desc, self.total, self.unit, self.n = ctx, desc.strip(), total, unit, 0
        ctx.bars.append(self)
        _draw(ctx, force=True)

    def text(self) -> str:
        def f(v: float) -> str:
            if self.unit == "B":
                return fmt_bytes(v)
            if self.unit == "s":
                return f"{int(v) // 60}:{int(v) % 60:02d}"
            return str(int(v))
        return f"{self.desc} {f(self.n)}/{f(self.total)}" if self.total else f"{self.desc} {f(self.n)}"

    def update(self, k: float = 1) -> None:
        self.n += k
        _draw(self.ctx)

    def refresh(self) -> None:
        _draw(self.ctx)

    def close(self) -> None:
        if self in self.ctx.bars:
            self.ctx.bars.remove(self)
        _draw(self.ctx, force=True)


def _draw(ctx: CourseCtx, force: bool = False) -> None:
    if ctx.slot is None:
        return
    now = time.monotonic()
    if not force and now - ctx.last_draw < 0.25:
        return
    ctx.last_draw = now
    parts = [b.text() for b in ctx.bars[-3:]]
    line = f"  {ctx.tag}: " + (" › ".join(parts) if parts else "working…")
    width = shutil.get_terminal_size((100, 20)).columns - 1
    ctx.slot.set_description_str(_short(line, max(width, 20)))


def bar(desc: str, total: Optional[float] = None, unit: str = "it", **kw):
    if S.slots:  # several courses at once: fold into the course's status line
        ctx = current()
        if ctx and ctx.slot is not None and ctx.owner == threading.get_ident():
            return _SlotBar(ctx, desc, total, unit)
        return _NullBar()
    return tqdm(total=total, desc=desc, unit=unit, leave=False, dynamic_ncols=True, disable=not enabled(), **kw)


def top_bar(desc: str, total: Optional[float] = None, unit: str = "it") -> tqdm:
    """A bar on the first line (above any course status lines), for the main thread."""
    return tqdm(total=total, desc=desc, unit=unit, position=0, leave=False, dynamic_ncols=True, disable=not enabled())


def byte_bar(desc: str, total: Optional[int]):
    if S.slots:
        return bar(_short(desc, 30), total=total, unit="B")
    return bar("    " + _short(desc), total=total, unit="B", unit_scale=True, unit_divisor=1024, miniters=1)


# ---------------------------------------------------------------- accounting
def expect(n: int) -> None:
    """Add (or with a negative number, remove) bytes we expect to download."""
    with S.lock:
        S.bytes_expected = max(S.bytes_expected + int(n or 0), S.bytes_done)


def add_bytes(n: int) -> None:
    from . import throttle

    throttle.note_bytes(n)
    ctx = current()
    with S.lock:
        S.bytes_done += n
        S.bytes_expected = max(S.bytes_expected, S.bytes_done)
        if ctx:
            ctx.bytes += n


def _accumulate() -> None:
    """Fold elapsed time into S.active if downloads are running. Call with S.lock held."""
    now = time.monotonic()
    if S.inflight > 0:
        S.active += now - S.last_mark
    S.last_mark = now


@contextmanager
def downloading() -> Iterator[None]:
    """Wrap an actual transfer, so download speed is measured over transfer time only."""
    ctx = current()
    with S.lock:
        _accumulate()
        S.inflight += 1
        if ctx:
            ctx.acc(time.monotonic())
            ctx.inflight += 1
    try:
        yield
    finally:
        with S.lock:
            _accumulate()
            S.inflight -= 1
            if ctx:
                ctx.acc(time.monotonic())
                ctx.inflight -= 1


def pdf_queued(n: int) -> None:
    with S.lock:
        S.pdf_pending += n
        S.pdf_queued_total += n


def pdf_finished(secs: float) -> None:
    with S.lock:
        S.pdf_pending -= 1
        S.pdf_done += 1
        S.pdf_secs += secs


def eta_seconds() -> Optional[float]:
    with S.lock:
        _accumulate()
        now = time.monotonic()
        remaining_bytes = max(S.bytes_expected - S.bytes_done, 0)
        rate = S.bytes_done / S.active if S.active > 1 else None
        running = [c for c in S.running if c.tracked]
        not_started = max(S.courses_total - S.courses_done - len(running), 0)
        remaining_courses = not_started + len(running)
        pdf_avg = S.pdf_secs / S.pdf_done if S.pdf_done else 0.0
        t_pdf = S.pdf_pending * pdf_avg / max(S.pdf_workers, 1)
        pdfs_per_course = S.pdf_queued_total / S.courses_done if S.courses_done else 0.0
        if remaining_courses and not S.overhead:
            return None
        t_over = 0.0
        if remaining_courses:
            per_course = sum(S.overhead) / len(S.overhead)
            t_over = per_course * not_started
            for c in running:
                c.acc(now)
                t_over += max(per_course - ((now - c.started) - c.active), 0.0)
        p = max(1, min(S.parallel, remaining_courses or 1))
    if remaining_bytes and not rate:
        return None
    t_main = (remaining_bytes / rate if rate else 0.0) + t_over / p
    if remaining_courses:
        t_main += pdfs_per_course * pdf_avg / max(S.pdf_workers, 1)  # PDFs of the last course
    return max(t_main, t_pdf)


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fmt_duration(sec: Optional[float]) -> str:
    if sec is None:
        return "estimating…"
    sec = int(round(sec))
    if sec < 60:
        return f"~{sec}s"
    h, m = divmod(sec // 60, 60)
    return f"~{h}h {m:02d}m" if h else f"~{m}m"


def status_line() -> str:
    from . import throttle

    pdfs = f" · {S.pdf_pending} PDFs queued" if S.pdf_pending > 0 else ""
    return (f"{fmt_bytes(S.bytes_done)}/{fmt_bytes(S.bytes_expected)}{pdfs} · ETA {fmt_duration(eta_seconds())}"
            f" · {throttle.summary()}")


# ------------------------------------------------------------ overall bar
def open_slots(n: int) -> None:
    """Reserve n status lines (one per course running at once). n <= 1: nested bars instead."""
    close_slots()
    if n <= 1 or not enabled():
        return
    for i in range(n):
        s = tqdm(total=0, position=i + 1, leave=False, bar_format="{desc}", dynamic_ncols=True)
        s.set_description_str("")
        S.slots.append(s)
        S.free_slots.put(s)


def close_slots() -> None:
    for s in S.slots:
        s.close()
    S.slots = []
    S.free_slots = queue.Queue()


def start_overall(total_courses: int, parallel: int = 1) -> None:
    S.courses_total = total_courses
    S.courses_done = 0
    S.parallel = max(1, parallel)
    S.overall = _OverallBar(total=total_courses, desc="Overall", position=0, leave=True, dynamic_ncols=True,
                            disable=not enabled(), bar_format="{desc}: {n_fmt}/{total_fmt} courses |{bar}| {status}")
    S.overall.set_status(status_line())
    open_slots(min(S.parallel, total_courses))
    S.stop.clear()

    def tick():
        while not S.stop.wait(1.0):
            if S.overall is not None:
                S.overall.set_status(status_line())

    threading.Thread(target=tick, daemon=True).start()


def start_course(tag: str, tracked: bool = True) -> CourseCtx:
    """Call from the course's thread. Binds a CourseCtx (and a status line) to it."""
    slot = None
    if S.slots:
        slot = S.free_slots.get()
    ctx = CourseCtx(tag, slot, tracked)
    _tls.ctx = ctx
    with S.lock:
        _accumulate()
        S.running.add(ctx)
    _draw(ctx, force=True)
    return ctx


def end_course(ctx: CourseCtx) -> None:
    with S.lock:
        _accumulate()
        S.running.discard(ctx)
        if ctx.tracked:
            ctx.acc(time.monotonic())
            S.overhead.append(max((time.monotonic() - ctx.started) - ctx.active, 0.0))
            S.courses_done += 1
    if ctx.slot is not None:
        ctx.bars.clear()
        ctx.slot.set_description_str("")
        S.free_slots.put(ctx.slot)
        ctx.slot = None
    _tls.ctx = None
    if ctx.tracked and S.overall is not None:
        S.overall.update(1)
        S.overall.set_status(status_line())


def close_overall() -> None:
    S.stop.set()
    close_slots()
    if S.overall is not None:
        S.overall.set_status(f"{fmt_bytes(S.bytes_done)} downloaded")
        S.overall.close()
        S.overall = None


class _OverallBar(tqdm):
    """tqdm with a free-form {status} field (postfix would add a stray leading comma)."""

    status = ""

    @property
    def format_dict(self):
        d = super().format_dict
        d["status"] = self.status
        return d

    def set_status(self, text: str) -> None:
        self.status = text
        self.refresh()


class TqdmHandler(logging.Handler):
    """Console log handler that prints above the progress bars instead of through them."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tqdm.write(self.format(record), file=sys.stdout)
        except Exception:
            self.handleError(record)


def install_log_prefix() -> None:
    """Prefix log lines from course threads with the course tag (when courses run in parallel)."""
    base = logging.getLogRecordFactory()
    if getattr(base, "_course_prefix", False):
        return  # already installed (main() called again in the same process)

    def factory(*a, **kw):
        rec = base(*a, **kw)
        ctx = current()
        if ctx is not None and S.parallel > 1 and isinstance(rec.msg, str):
            rec.msg = f"[{ctx.tag}] {rec.msg.lstrip()}"
        return rec

    factory._course_prefix = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
