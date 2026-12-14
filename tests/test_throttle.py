"""Simulations of the adaptive limiter. Usage: python tests/test_throttle.py"""
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from canvas_downloader.throttle import AdaptiveLimiter  # noqa: E402


def rate_limited_server(capacity=10, jobs=600, workers=40):
    """Requests beyond `capacity` at once get HTTP 429. The limit should settle near capacity."""
    lim = AdaptiveLimiter("api", start=4, maximum=40)
    active, lock, stats = [0], threading.Lock(), {"429": 0, "ok": 0}
    history = []

    def request(_):
        with lim.slot():
            with lock:
                active[0] += 1
                over = active[0] > capacity
            time.sleep(0.02)
            with lock:
                active[0] -= 1
            if over:
                stats["429"] += 1
                lim.throttled(0.05, "HTTP 429")
            else:
                stats["ok"] += 1
                lim.success()
            history.append(int(lim.limit))

    t = time.time()
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(request, range(jobs)))
    tail = history[len(history) // 2:]
    avg = sum(tail) / len(tail)
    print(f"rate-limited server (capacity {capacity}): avg limit in 2nd half {avg:.1f}, peak {max(history)}, "
          f"429s {stats['429']}/{jobs}, {time.time() - t:.1f}s")
    return 0.4 * capacity <= avg <= 1.5 * capacity and stats["429"] < jobs * 0.15


def bandwidth_capped_link(total_bps=4_000_000, per_conn_bps=1_000_000, seconds=14):
    """Each connection gets min(per_conn, total/n). Gains stop at total/per_conn = 4 connections."""
    lim = AdaptiveLimiter("files", start=1, maximum=40, bulk=True)
    lim.WINDOW, lim.HOLD = 0.5, 3.0
    active, lock, stop = [0], threading.Lock(), time.time() + seconds
    history = []

    def download(_):
        while time.time() < stop:
            with lim.slot():
                with lock:
                    active[0] += 1
                for _ in range(10):
                    with lock:
                        n = active[0]
                    rate = min(per_conn_bps, total_bps / n)
                    time.sleep(0.02)
                    lim.add_bytes(int(rate * 0.02))
                with lock:
                    active[0] -= 1
            history.append(int(lim.limit))

    with ThreadPoolExecutor(40) as ex:
        list(ex.map(download, range(40)))
    tail = history[len(history) // 2:]
    avg = sum(tail) / len(tail)
    print(f"bandwidth-capped link (saturates at 4): avg limit in 2nd half {avg:.1f}, peak {max(history)}")
    return 3 <= avg <= 9


if __name__ == "__main__":
    ok = rate_limited_server() & bandwidth_capped_link()
    print("THROTTLE TEST", "PASSED" if ok else "FAILED")
    sys.exit(0 if ok else 1)
