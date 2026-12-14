"""Static, self-contained HTML pages for browsing the archive offline."""
from __future__ import annotations

import glob
import html
import json
from pathlib import Path
from typing import Callable, Iterable, Optional

from bs4 import BeautifulSoup

from .utils import rel

esc = html.escape

CSS = """
:root{--bg:#fff;--fg:#1f2328;--muted:#656d76;--line:#d0d7de;--card:#f6f8fa;--accent:#b3a369;--link:#0b5cad;--nav:#003057;--navfg:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;--line:#30363d;--card:#161b22;--link:#58a6ff;--nav:#0b1f33}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--link)}header.top{background:var(--nav);color:var(--navfg);padding:10px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header.top a{color:var(--navfg);text-decoration:none}header.top .crumbs{opacity:.85;font-size:13px}
.wrap{display:flex;max-width:1280px;margin:0 auto}
nav.side{flex:0 0 200px;padding:16px;border-right:1px solid var(--line);min-height:calc(100vh - 48px)}
nav.side a{display:block;padding:5px 8px;border-radius:6px;text-decoration:none;color:var(--fg)}
nav.side a:hover,nav.side a.on{background:var(--card)}
main{flex:1;min-width:0;padding:20px 24px 60px}
h1{font-size:24px;margin:0 0 12px}h2{font-size:19px;margin:28px 0 10px;border-bottom:1px solid var(--line);padding-bottom:4px}
.meta{color:var(--muted);font-size:13px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 16px;margin:12px 0}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:14px}th,td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{background:var(--card)}td.num{text-align:right;white-space:nowrap}
.tag{display:inline-block;font-size:12px;padding:1px 8px;border-radius:10px;border:1px solid var(--line);color:var(--muted);margin-right:4px}
.tag.late,.tag.missing{color:#cf222e;border-color:#cf222e}.tag.ok{color:#1a7f37;border-color:#1a7f37}
.content img,.content video,.content iframe{max-width:100%;height:auto}.content table{width:auto}
ul.tree{list-style:none;padding-left:18px}ul.tree li{margin:3px 0}
.entry{border-left:3px solid var(--line);padding:6px 0 6px 12px;margin:10px 0}
.entry .who{font-weight:600}.entry .when{color:var(--muted);font-size:12px;margin-left:6px}
details summary{cursor:pointer}pre{white-space:pre-wrap;word-break:break-word;background:var(--card);padding:10px;border-radius:6px;overflow:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.grid .card{margin:0}.muted{color:var(--muted)}
video{max-width:100%;background:#000;border-radius:6px}
@media (max-width:760px){.wrap{display:block}nav.side{min-height:0;border-right:0;border-bottom:1px solid var(--line);display:flex;flex-wrap:wrap;gap:2px}main{padding:16px}}
@media print{nav.side,header.top{display:none!important}.wrap{display:block}main{padding:0!important}a{color:#0b5cad}:root{--bg:#fff;--fg:#000;--card:#f6f8fa;--line:#d0d7de;--muted:#555}.card{break-inside:avoid}}
"""

NAV_ITEMS = [
    ("index.html", "Home"),
    ("syllabus.html", "Syllabus"),
    ("announcements/index.html", "Announcements"),
    ("modules.html", "Modules"),
    ("pages/index.html", "Pages"),
    ("assignments/index.html", "Assignments"),
    ("quizzes/index.html", "Quizzes"),
    ("discussions/index.html", "Discussions"),
    ("grades.html", "Grades"),
    ("files/index.html", "Files"),
    ("media/index.html", "Media Gallery"),
    ("gradescope/index.html", "Gradescope"),
]


def page(
    title: str,
    body: str,
    *,
    cur_file: Path,
    course_root: Optional[Path] = None,
    course_title: str = "",
    archive_root: Optional[Path] = None,
    nav_present: Optional[set[str]] = None,
) -> str:
    cur_dir = cur_file.parent
    crumbs = []
    if archive_root:
        crumbs.append(f'<a href="{rel(archive_root / "index.html", cur_dir)}">All courses</a>')
    if course_root:
        crumbs.append(f'<a href="{rel(course_root / "index.html", cur_dir)}">{esc(course_title)}</a>')
    nav = ""
    if course_root:
        links = []
        for target, label in NAV_ITEMS:
            if nav_present is not None and target not in nav_present:
                continue
            t = course_root / target
            on = ' class="on"' if t == cur_file else ""
            links.append(f'<a{on} href="{rel(t, cur_dir)}">{label}</a>')
        nav = f'<nav class="side">{"".join(links)}</nav>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head>
<body><header class="top"><span class="crumbs">{' › '.join(crumbs)}</span></header>
<div class="wrap">{nav}<main><h1>{esc(title)}</h1>
{body}
</main></div></body></html>"""


Resolver = Callable[[str, str], Optional[Path]]
"""resolve(url, tag_name) -> local file path or None (leave as-is)."""

VIDEO_EXT = {".mp4", ".m4v", ".webm", ".mov", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".ogg", ".aac"}


def rewrite_html(fragment: str, cur_file: Path, resolve: Resolver) -> str:
    """Rewrite Canvas/Kaltura URLs in an HTML fragment to point at local copies."""
    if not fragment:
        return ""
    soup = BeautifulSoup(fragment, "html.parser")
    cur_dir = cur_file.parent
    for tag in soup.find_all(["a", "img", "iframe", "video", "audio", "source", "embed", "object", "link"]):
        attr = {"a": "href", "link": "href", "object": "data"}.get(tag.name, "src")
        url = tag.get(attr)
        if not url and tag.name == "a":
            url = tag.get("data-api-endpoint")
        if not url:
            continue
        local = resolve(url, tag.name)
        if not local:
            if tag.name == "iframe" and url.startswith("http"):
                # Keep the embed for browsers, plus a visible link (shows up in PDFs).
                note = soup.new_tag("p")
                a = soup.new_tag("a", href=url)
                a.string = "Embedded content: " + url
                note.append(a)
                tag.insert_after(note)
            continue
        href = rel(local, cur_dir)
        ext = local.suffix.lower()
        if tag.name == "iframe":
            # Replace players / previews with native elements or a link.
            if ext in VIDEO_EXT:
                new = soup.new_tag("video", controls="", preload="metadata", src=href)
                for vtt in sorted(local.parent.glob(glob.escape(local.stem) + "*.vtt")):
                    new.append(soup.new_tag("track", kind="subtitles", src=rel(vtt, cur_dir), label=vtt.stem[len(local.stem):].strip(" .-_") or "Captions"))
            elif ext in AUDIO_EXT:
                new = soup.new_tag("audio", controls="", src=href)
            elif ext == ".pdf" or ext == ".html":
                new = soup.new_tag("iframe", src=href, style="width:100%;height:80vh;border:1px solid #ccc")
            else:
                new = soup.new_tag("a", href=href)
                new.string = local.name
            tag.replace_with(new)
            continue
        tag[attr] = href
        for junk in ("data-api-endpoint", "data-api-returntype", "srcset", "data-download-url"):
            if tag.has_attr(junk):
                del tag[junk]
        if tag.name == "a" and tag.has_attr("target"):
            del tag["target"]
    return str(soup)


def table(headers: Iterable[str], rows: Iterable[Iterable[str]], num_cols: Iterable[int] = ()) -> str:
    nc = set(num_cols)
    headers = list(headers)
    head = "".join(f"<th>{esc(h)}</th>" for h in headers) if any(headers) else ""
    body = []
    for r in rows:
        body.append("<tr>" + "".join(f'<td{" class=num" if i in nc else ""}>{c}</td>' for i, c in enumerate(r)) + "</tr>")
    thead = f"<thead><tr>{head}</tr></thead>" if head else ""
    return f"<table>{thead}<tbody>{''.join(body)}</tbody></table>"


def link(target: Optional[Path], text: str, cur_file: Path) -> str:
    if not target:
        return esc(text)
    return f'<a href="{rel(target, cur_file.parent)}">{esc(text)}</a>'


def json_block(data, summary: str = "Raw data") -> str:
    return f"<details><summary>{esc(summary)}</summary><pre>{esc(json.dumps(data, indent=2, ensure_ascii=False, default=str))}</pre></details>"
