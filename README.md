# canvas-downloader (Georgia Tech) (Created entirely using Claude Code)

Saves **everything** from all your current and past Canvas courses on
`gatech.instructure.com` to your computer: files, slides, pages, assignments with your
submissions, grades, modules, discussions, quizzes, Media Gallery lecture videos and your
**Gradescope** submissions.

Everything is stored as ordinary files (PDF, MP4, CSV, original uploads), so you can
browse it years from now without this program, Canvas or an internet connection.

> Not affiliated with or endorsed by Georgia Tech, Instructure, Kaltura or Gradescope.
> It only downloads what your own account can already see. Keep course material for
> your own use and follow GT's policies and your instructors' copyright terms.

---

## Quick start

You need **Python 3.10 or newer** and **git**. Works on Linux, macOS, Windows (via WSL)
and natively on Windows.

```bash
git clone https://github.com/rayNotGlorious/canvas-downloader.git
cd canvas-downloader
./setup.sh                 # creates .venv, installs everything (including the PDF browser)
source .venv/bin/activate
canvas-downloader          # opens a login window, then downloads everything
```

The first time you run it, a browser window opens:

1. Log in to Canvas as usual (GT SSO + Duo). The program notices and continues.
2. The window then opens Gradescope. Click **School Credentials → Georgia Institute of
   Technology**. If you don't use Gradescope, just close the window.
3. The window closes and the download starts. A full archive is often tens of GB and can
   take a few hours. You can stop it at any time (Ctrl+C) and run it again later.

When it finishes, open **`CanvasArchive/index.pdf`** (or `index.html`).

**Optional extras:**
* **ffmpeg** (`sudo apt install ffmpeg` / `brew install ffmpeg`) is used for videos that
  are only available as streams, and to merge the best-quality YouTube video and audio.
* YouTube lectures linked in the Media Gallery are downloaded with **yt-dlp**, which
  `setup.sh` installs for you.

### Windows

**WSL (recommended).** Install WSL (`wsl --install` in PowerShell, then reboot), open the
Ubuntu prompt and follow the Quick start. You may need `sudo apt install python3-venv git`
first. On Windows 11 the login window appears as a normal window (WSLg). To put the
archive somewhere you can find it in File Explorer:

```bash
canvas-downloader -o /mnt/c/Users/<you>/Documents/CanvasArchive
```

Writing to `/mnt/c` is a bit slower. Alternatively, keep the default location and run
`explorer.exe CanvasArchive` to open it.

**Native Windows (PowerShell):**

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -e .
python -m playwright install chromium
canvas-downloader
```

File and folder names are made Windows-safe and kept short so paths stay under the
260-character limit.

### Manual install (any OS)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
python -m playwright install chromium    # used for login and to create the PDFs
# Linux only, if Chromium complains about missing libraries:
python -m playwright install-deps chromium
```

`python -m canvas_downloader` works the same as `canvas-downloader`.

---

## Usage

```bash
canvas-downloader                        # everything
canvas-downloader --list                 # show your courses and their IDs
canvas-downloader -c 123456              # one course (repeat -c for more)
canvas-downloader -t "Spring 2025"       # one term
canvas-downloader --skip media           # skip the (large) videos
canvas-downloader --no-gradescope        # Canvas only
canvas-downloader --gradescope-only      # Gradescope only
canvas-downloader --no-pdf               # HTML only, faster
canvas-downloader -o /path/to/archive -v # other folder, verbose log
canvas-downloader --browser-login        # log in again (e.g. a different account)
canvas-downloader --help                 # all options
```

### Running it again

Re-running is safe and is the normal way to finish an archive or pick up new content:

* **Already-downloaded files are never downloaded again or overwritten.** (Canvas files
  and lecture videos don't change after they are posted.)
* **Interrupted downloads resume** where they stopped, instead of starting over.
* **Videos that failed** in an earlier run are retried automatically. They're listed under
  *Archive notes* on the course's home page until they succeed.
* Pages, grades and other text are refreshed, and PDFs are only re-created when their
  content changed.

### Login is remembered

After you log in, the session cookies are saved to `~/.cache/canvas_downloader/session.json`
(readable only by you). Later runs reuse them without opening a window until Canvas
expires the session. **Delete that file to sign the program out.** If a session expires
partway through a long run, the program stops with a message; run it again to continue.

Alternatives, for when no browser window can be shown (copy `.env.example` to `.env`):
* `CANVAS_COOKIE` / `GRADESCOPE_COOKIE`: the `Cookie` request header from your browser's
  DevTools (F12 → Network → reload → first request).
* `CANVAS_TOKEN`: a Canvas access token, if your account is allowed to create one.
* `GRADESCOPE_EMAIL` / `GRADESCOPE_PASSWORD`, if you have set a Gradescope password.

---

## What you get

```
CanvasArchive/
├── index.pdf / index.html        ← start here: all courses by term
├── README.txt
├── Courses/
│   └── Fall 2024/
│       └── CS-1332 Data Structures/
│           ├── index.pdf  syllabus.pdf  modules.pdf  grades.pdf  grades.csv
│           ├── pages/  assignments/  quizzes/  discussions/  announcements/
│           ├── files/  media/  gradescope/  _assets/  _data/
├── Gradescope/                   ← Gradescope courses with no matching Canvas course
└── _logs/                        ← a log of every run
```

| Canvas | Saved as |
|---|---|
| Course info, instructors, term, final/current grade | `index.pdf` |
| Syllabus | `syllabus.pdf` |
| Modules (order, headers, links to each item) | `modules.pdf` |
| Pages | `pages/*.pdf` |
| Assignments: description, due dates, rubric and your scores, class stats | `assignments/<name>/index.pdf` |
| **Your submissions**: every attempt's files, text, URLs, recordings | `assignments/<name>/submission/attempt N/` |
| Instructor comments and their attachments | `assignments/<name>/submission/comments/` |
| Classic quizzes: instructions, your attempts and scores | `quizzes/*.pdf` |
| Discussions with all replies, and announcements | `discussions/`, `announcements/` |
| Grades, weights, totals | `grades.pdf`, `grades.csv` |
| Files tab (folder structure kept) | `files/…` |
| Files linked in content but hidden from the Files tab | `files/_from_course_content/` |
| **Media Gallery** (Kaltura, incl. linked YouTube lectures), with captions | `media/*.mp4` |
| Videos embedded in pages/modules | `media/embedded/` |
| Canvas media uploads/recordings | `media/canvas/` |
| **Gradescope**: graded PDFs, submission zips/code, scores, autograder results | `gradescope/<assignment>/` |

Every page is also saved as HTML (open `index.html` for a Canvas-like sidebar) and the
raw API data is kept in `_data/`. Original files are kept exactly as uploaded; PDFs are
added alongside. Each Gradescope course is matched to its Canvas course by course code
and term.

---

## Speed and parallel downloads

Several courses, files and videos are downloaded at once. The number of simultaneous
connections **adapts to how the servers respond**: it backs off when Canvas, Kaltura or
Gradescope push back (HTTP 429/503, rate-limit headers, timeouts) and grows while
responses are clean and your total download speed keeps improving.

| Traffic | Starts at | Maximum (default) | Change the maximum with |
|---|---|---|---|
| Courses at once | 5 | 5 | `--parallel-courses N` |
| Canvas API requests | 6 | 24 | |
| File downloads | 8 | 32 | `-w N` |
| Video downloads | 3 | 8 | `--parallel-videos N` |
| Gradescope requests | 3 | 10 | |

The current limits are shown in the progress bar (`api×12 files×20 videos×6`), and the
summary at the end reports peaks and how often each server pushed back.
`--fixed-parallel` always uses the maximums; `--parallel-courses 1` is gentler and
shows detailed per-file progress bars.

The terminal shows an overall bar with the estimated time left and one line per course:

```
Overall: 14/42 courses |██████▌      | 6.2 GB/18.4 GB · 120 PDFs queued · ETA ~48m · api×12 files×20 videos×6
  CS-2200-A: files 31/79 › lecture12.pptx 12.0 MB/40.1 MB
  PHYS-2212: media gallery 3/20 › 2024-08-30 Lecture 5 [1_ab12cd34].mp4 210.0 MB/525.3 MB
```

The estimate starts as "estimating…" and may rise early on as videos are discovered.
Use `--no-progress` for plain log lines.

---

## Privacy

* `~/.cache/canvas_downloader/session.json`, `.env` and the browser profile in
  `~/.cache/canvas_downloader/browser` let anyone act as you on Canvas and Gradescope.
  **Never share or commit them.** (`.gitignore` already excludes `.env` and `CanvasArchive/`.)
* Your archive contains your grades and submissions, so keep it private.
* Tokens are removed from the logs, but logs and `_data/kaltura_debug/` pages still
  contain your course names. Look through them before attaching them to an issue.

---

## Limitations

* **Closed courses**: once GT closes a past course to students, Canvas returns nothing
  for it. These are listed and skipped, so archive before courses close.
* **Locked, unpublished or hidden content** you can't see in Canvas can't be downloaded.
  It's listed under *Archive notes* on the course home page. For example, the Media
  Gallery may say a channel has 75 videos while only 36 are published to students.
* **Quiz questions** are only available for some quiz settings. New Quizzes aren't
  available through the API.
* **Annotations drawn in Canvas DocViewer** aren't exposed. Comments, rubric scores and
  comment attachments are saved.
* **Media Gallery and Gradescope** have no official student API. The program uses the same
  web pages your browser does, so changes on their side may break these parts. If the
  Media Gallery can't be opened, the pages it saw are saved to
  `<course>/_data/kaltura_debug/` for troubleshooting.
* **Gradescope code submissions** have no graded PDF. The autograder results, the
  submission ZIP and the code-viewer files are saved instead.

## Troubleshooting

| Problem | Try |
|---|---|
| Login window never appears (WSL on Windows 10, SSH) | Use `CANVAS_COOKIE` in `.env` (see above) |
| "Executable doesn't exist" / Chromium errors | `python -m playwright install chromium` (Linux: also `install-deps chromium`) |
| Gradescope step hangs after logging in | Close the window; Canvas downloads continue. Or set `GRADESCOPE_COOKIE` |
| Some videos say "Not downloaded" | Run again; failed videos are retried. Install ffmpeg for stream-only videos |
| Session expired mid-run | Run again; it continues where it stopped |
| Too slow / server errors | Defaults adapt automatically; `--parallel-courses 1` is the gentlest |

---

## Contributing and tests

See [CONTRIBUTING.md](CONTRIBUTING.md). The tests run the whole program against a local
mock Canvas server, so no account is needed:

```bash
python tests/smoke_test.py            # add --cookie or --ratelimit for other modes
python tests/incremental_test.py      # re-runs, retries, resume, no re-downloads
python tests/test_throttle.py         # adaptive parallelism simulations
```

Inspired by [RoryQo/Canvas-Course-Downloader](https://github.com/RoryQo/Canvas-Course-Downloader).
Licensed under the [MIT License](LICENSE).
