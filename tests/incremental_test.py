"""Re-run behaviour: nothing already downloaded is rewritten, failures are retried,
interrupted downloads resume. Usage: python tests/incremental_test.py [outdir]"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mock_canvas  # noqa: E402

mock_canvas.patch_offline()
srv, base = mock_canvas.start()
os.environ.update(CANVAS_URL=base, CANVAS_TOKEN="test")
for k in ("CANVAS_COOKIE", "GRADESCOPE_COOKIE", "GRADESCOPE_EMAIL", "GRADESCOPE_PASSWORD"):
    os.environ.pop(k, None)
from canvas_downloader.cli import main  # noqa: E402

out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp()) / "archive"
course = out / "Courses" / "Fall 2024" / "CS-1332 Data Structures"
video = course / "media" / "2024-08-30 Lecture 1 [1_abcdefgh].mp4"
lecture = course / "files" / "Lectures" / "Week 1" / "lecture1.pdf"
results: dict[str, bool] = {}


def run() -> int:
    return main(["-o", str(out), "--env", "/nonexistent", "-c", "101", "--no-gradescope"])


def snapshot() -> dict[str, float]:
    """mtime of every archive file except run logs, raw API JSON, and the per-run 'last updated' pages."""
    skip_dirs = {"_logs", "_data"}
    dated = {out / "index.html", out / "index.pdf", course / "index.html", course / "index.pdf"}
    return {str(p): p.stat().st_mtime for p in out.rglob("*")
            if p.is_file() and not skip_dirs & set(p.relative_to(out).parts) and p not in dated}


def state() -> dict:
    return json.loads((course / "_data" / "media_state.json").read_text())


# 1. First run: the gallery video's server returns 404 → recorded as failed, not fatal.
mock_canvas.Handler.FAIL_VIDEO = True
rc = run()
results["run 1 completes"] = rc == 0
results["failed video recorded"] = state().get("1_abcdefgh", {}).get("status") == "failed" and not video.exists()
home = (course / "index.html").read_text()
results["failure listed on course home"] = "could not be downloaded" in home and "Lecture 1" in home

# 2. Second run: the video works again → retried and downloaded; nothing else rewritten.
mock_canvas.Handler.FAIL_VIDEO = False
before = snapshot()
time.sleep(1.1)
rc = run()
after = snapshot()
results["run 2 completes"] = rc == 0
results["failed video retried and downloaded"] = video.exists() and state()["1_abcdefgh"]["status"] == "ok"
changed = sorted(p for p in before if after.get(p) != before[p])
media_pages = {str(course / "media" / "index.html"), str(course / "media" / "index.pdf")}  # now shows the video
unexpected = [p for p in changed if p not in media_pages]
results["unchanged files left alone"] = not unexpected
if unexpected:
    print("rewritten without a change:", unexpected[:10])

# 3. An interrupted video download: leave a half-written .part with its resume key.
video.unlink()
part = video.with_name(video.name + ".part")
part.write_bytes(mock_canvas.MP4[:5000])
video.with_name(video.name + ".part.key").write_text("0_f1:1")
mock_canvas.Handler.ranged = 0
rc = run()
results["run 3 completes"] = rc == 0
results["interrupted video resumed (Range)"] = (mock_canvas.Handler.ranged == 1 and video.exists()
                                               and video.read_bytes() == mock_canvas.MP4 and not part.exists())

# 4. Files already downloaded are never re-fetched or overwritten, even if the server now
#    reports something different (course files are static).
mock_canvas.Handler.api_calls.clear()
before = {str(p): p.stat().st_mtime for p in (lecture, video)}
rc = run()
results["existing files not re-downloaded"] = rc == 0 and before == {str(p): p.stat().st_mtime for p in (lecture, video)}
results["no Kaltura lookups for videos already on disk"] = not any(
    c in mock_canvas.Handler.api_calls for c in ("flavorAsset.list", "flavorAsset.getUrl"))

print()
for k, v in results.items():
    print(("PASS " if v else "FAIL ") + k)
ok = all(results.values())
print("\nINCREMENTAL TEST", "PASSED" if ok else "FAILED", "→", out)
sys.exit(0 if ok else 1)
