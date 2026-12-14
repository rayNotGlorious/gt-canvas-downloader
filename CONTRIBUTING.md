# Contributing

Bug reports and pull requests are welcome.

## Development setup

```bash
./setup.sh                          # or: python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m playwright install chromium
```

## Tests

All tests run offline against a mock Canvas/Kaltura server (`tests/mock_canvas.py`):

```bash
.venv/bin/python -m pyflakes canvas_downloader tests
.venv/bin/python tests/test_throttle.py          # adaptive parallelism simulation
.venv/bin/python tests/smoke_test.py             # full pipeline (add --cookie or --ratelimit)
.venv/bin/python tests/incremental_test.py       # re-runs: skip, retry failures, resume
```

When Canvas, Kaltura or Gradescope change their pages, the scraping parts may need
updating. If you report such a problem, the run log in `CanvasArchive/_logs/` and the
pages saved in `<course>/_data/kaltura_debug/` help a lot. **Before sharing them, check
them for personal information.** Session tokens are redacted from logs automatically,
but the pages and logs still contain your name, courses and grades.

## Code map

| File | What it does |
|---|---|
| `cli.py` | Command line, login, scheduling courses in parallel, summary |
| `course.py` | Archives one Canvas course (fetch → download → render HTML) |
| `canvas_api.py` | Canvas REST client (pagination, rate limits, cookie or token auth) |
| `auth.py` | Browser login (Playwright) and the saved session |
| `kaltura.py` | Media Gallery / embedded videos (LTI launch into Kaltura KAF, downloads) |
| `gradescope.py` | Gradescope scraping (graded copies, code, autograder results) |
| `pdf.py` | HTML → PDF in background Chromium workers |
| `throttle.py` | Adaptive concurrency limits per kind of traffic |
| `progress.py` | Progress bars, per-course status lines, ETA |
| `html_render.py` | Offline HTML pages (layout, link rewriting) |
