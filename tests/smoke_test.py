"""End-to-end smoke test against the mock Canvas server. Usage: python tests/smoke_test.py [outdir]"""
import os
import sys
import tempfile
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mock_canvas  # noqa: E402

mock_canvas.patch_offline()
srv, base = mock_canvas.start()
# --ratelimit: the mock rejects >1 simultaneous API calls like Canvas does (403 Rate Limit Exceeded)
if "--ratelimit" in sys.argv:
    sys.argv.remove("--ratelimit")
    mock_canvas.Handler.RATE_CAP = 1
# --cookie: authenticate like a browser session instead of with a token
use_cookie = "--cookie" in sys.argv
if use_cookie:
    sys.argv.remove("--cookie")
out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp()) / "archive"
if use_cookie:
    os.environ.update(CANVAS_URL=base, CANVAS_COOKIE="canvas_session=ok")
    os.environ.pop("CANVAS_TOKEN", None)
else:
    os.environ.update(CANVAS_URL=base, CANVAS_TOKEN="test")
    os.environ.pop("CANVAS_COOKIE", None)
for k in ("GRADESCOPE_COOKIE", "GRADESCOPE_EMAIL", "GRADESCOPE_PASSWORD"):
    os.environ.pop(k, None)

from canvas_downloader.cli import main  # noqa: E402

rc = main(["-o", str(out), "--env", "/nonexistent"] + sys.argv[2:])
course = out / "Courses" / "Fall 2024" / "CS-1332 Data Structures"
expect = [
    "index.html", "index.pdf", "syllabus.pdf", "modules.pdf", "grades.csv", "grades.pdf",
    "pages/Welcome.pdf", "pages/Week 1.html", "assignments/HW1_ Lists/index.pdf",
    "assignments/HW1_ Lists/submission/attempt 1/MyList.java",
    "files/Lectures/Week 1/lecture1.pdf", "files/notes_ draft_.txt", "files/_from_course_content/policy.pdf",
    "discussions/Intro thread.pdf", "announcements/2024-08-19 Welcome!.pdf", "quizzes/Quiz 1.pdf",
]
expect += ["media/2024-08-30 Lecture 1 [1_abcdefgh].mp4", "media/2024-08-30 Lecture 1 [1_abcdefgh].English.vtt", "media/index.pdf",
           "media/2024-08-30 Guest lecture [1_ytubeaaa].mp4",          # YouTube-hosted gallery entry
           "media/canvas/Recording [m-testmedia1].mp4", "media/canvas/Recording [m-testmedia1].en.vtt"]
missing = [e for e in expect if not (course / e).exists()]
if list((course / "media").glob("*1_othercrs*")):
    missing.append("(downloaded another course's video from the root gallery category!)")
for other in ("CS-2110 Computer Organization", "MATH-1554 Linear Algebra"):
    for e in ("index.pdf", "files/Lectures/Week 1/lecture1.pdf", "assignments/HW1_ Lists/submission/attempt 1/MyList.java"):
        if not (out / "Courses" / "Fall 2024" / other / e).exists():
            missing.append(f"{other}/{e}")
html = (course / "pages" / "Welcome.html").read_text()
checks = {
    "page link rewritten": 'href="Week%201.html"' in html,
    "file link rewritten": "files/Lectures/Week%201/lecture1.pdf" in html,
    "youtube link kept visible": "Embedded content: https://www.youtube.com" in html,
    "equation image localized": "_assets/" in (course / "syllabus.html").read_text(),
    "root index": (out / "index.pdf").exists() and (out / "README.txt").exists(),
}
if mock_canvas.Handler.RATE_CAP:
    print(f"rate limit: mock rejected {mock_canvas.Handler.rejected} API calls")
print("\nmissing:", missing or "none")
for k, v in checks.items():
    print(("PASS " if v else "FAIL ") + k)
ok = rc == 0 and not missing and all(checks.values())
print("\nSMOKE TEST", "PASSED" if ok else "FAILED", "→", out)
sys.exit(0 if ok else 1)
