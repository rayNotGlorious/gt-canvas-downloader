"""A tiny fake Canvas server for an offline end-to-end smoke test.

Run:  python tests/mock_canvas.py   (then point CANVAS_URL at it)
or:   python tests/smoke_test.py    (starts it and runs the downloader)
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


KS_LIMITED = "djJ8MjAxOTAzMXxsaW1pdGVkLWFjdGlvbnMta3MtdGhhdC1rYWx0dXJhLXJlamVjdHM="  # like GT's first KS
KS = "djJ8MjAxOTAzMXxtb2NrLWthbHR1cmEtc2Vzc2lvbi1mb3ItdGVzdGluZy1vbmx5"
ENTRY = "1_abcdefgh"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8192
SRT = b"1\n00:00:00,000 --> 00:00:02,000\nHello\n"
YT_ENTRY = "1_ytubeaaa"      # gallery entry that only links to YouTube
CANVAS_MEDIA = "m-testmedia1"  # Canvas "m-" recording, only reachable via /media_objects/<id>/info
EXTRA = {102: ("CS-2110 Computer Organization", "CS-2110"), 103: ("MATH-1554 Linear Algebra", "MATH-1554")}


def kaf(port: int) -> str:
    return f"http://kaf.kaltura.localhost:{port}"


def routes(base: str) -> dict:
    r = course_routes(base, 101)
    for cid, (name, code) in EXTRA.items():
        cr = course_routes(base, cid)
        course = dict(cr["/api/v1/courses"][0], id=cid, name=name, course_code=code, tabs=[{"id": "home", "label": "Home"}])
        cr["/api/v1/courses"] = [course]
        if cid == 103:  # Canvas sometimes returns null entries in submission_history (crashed CS-2340)
            sub = cr["/api/v1/courses/103/students/submissions"][0]
            sub["submission_history"] = [None] + sub["submission_history"]
            sub["submission_comments"] = [None] + sub["submission_comments"]
        for k, v in cr.items():
            if k == "/api/v1/courses":
                r[k].append(course)
            elif k.startswith(f"/api/v1/courses/{cid}"):
                r[k] = v
    return r


def course_routes(base: str, c: int) -> dict:
    f = lambda fid, name, folder=11: {"id": fid, "display_name": name, "filename": name, "folder_id": folder,
                                      "size": len(f"content of {name}"), "url": f"{base}/files/{fid}/download?verifier=x"}
    return {
        "/api/v1/users/self": {"id": 1, "name": "Test Student"},
        "/api/v1/courses": [{"id": c, "name": "CS-1332 Data Structures", "course_code": "CS-1332",
                             "term": {"name": "Fall 2024", "start_at": "2024-08-19T00:00:00Z"},
                             "syllabus_body": f'<p>Read <a href="/courses/{c}/files/3/download">the policy</a>.</p>'
                                              f'<img src="/equation_images/x%5E2">',
                             "teachers": [{"display_name": "Prof. X"}],
                             "tabs": [{"id": "home", "label": "Home"},
                                      {"id": "context_external_tool_555", "label": "Media Gallery"}],
                             "enrollments": [{"type": "student", "computed_current_score": 93.5}]},
                            {"id": 999, "access_restricted_by_date": True}],
        f"/api/v1/courses/{c}/folders": [{"id": 10, "full_name": "course files"},
                                         {"id": 11, "full_name": "course files/Lectures/Week 1"}],
        f"/api/v1/courses/{c}/files": [f(1, "lecture1.pdf"), f(2, "notes: draft?.txt", 10)],
        f"/api/v1/courses/{c}/files/3": f(3, "policy.pdf", 10),
        f"/api/v1/courses/{c}/pages": [{"url": "welcome", "title": "Welcome"}, {"url": "week-1", "title": "Week 1"}],
        f"/api/v1/courses/{c}/pages/welcome": {"url": "welcome", "title": "Welcome", "front_page": True, "page_id": 7,
            "body": f'<p>See <a href="{base}/courses/{c}/pages/week-1">Week 1</a> and '
                    f'<a href="/courses/{c}/files/1?wrap=1" data-api-endpoint="{base}/api/v1/courses/{c}/files/1">slides</a>.</p>'
                    f'<iframe src="https://www.youtube.com/embed/abc"></iframe>'
                    + (f'<iframe data-media-id="{CANVAS_MEDIA}" src="/media_objects_iframe/{CANVAS_MEDIA}?type=video"></iframe>'
                       if c == 101 else "")},
        f"/api/v1/courses/{c}/pages/week-1": {"url": "week-1", "title": "Week 1", "page_id": 8,
            "body": f'<p>Homework: <a href="/courses/{c}/assignments/201">HW1</a></p>'},
        f"/api/v1/courses/{c}/assignment_groups": [{"id": 1, "name": "Homework", "group_weight": 40, "position": 1}],
        f"/api/v1/courses/{c}/assignments": [{"id": 201, "name": "HW1: Lists", "assignment_group_id": 1, "points_possible": 10,
            "due_at": "2024-09-01T03:59:00Z", "submission_types": ["online_upload"], "description": "<p>Implement a list.</p>",
            "score_statistics": {"mean": 8.1, "max": 10, "min": 3},
            "rubric": [{"id": "r1", "description": "Correctness", "points": 10,
                        "ratings": [{"id": "a", "description": "Full", "points": 10}, {"id": "b", "description": "None", "points": 0}]}]}],
        f"/api/v1/courses/{c}/students/submissions": [{"assignment_id": 201, "score": 9, "grade": "9", "workflow_state": "graded",
            "submitted_at": "2024-08-31T12:00:00Z", "late": False,
            "rubric_assessment": {"r1": {"points": 9, "rating_id": "a", "comments": "Nice"}},
            "submission_history": [{"attempt": 1, "submitted_at": "2024-08-31T12:00:00Z", "workflow_state": "graded",
                                    "attachments": [f(501, "MyList.java")]}],
            "submission_comments": [{"id": 9, "author_name": "TA", "comment": "Good job", "created_at": "2024-09-02T00:00:00Z"}]}],
        f"/api/v1/courses/{c}/quizzes": [{"id": 301, "title": "Quiz 1", "points_possible": 5, "assignment_id": None, "description": "<p>Q</p>"}],
        f"/api/v1/courses/{c}/quizzes/301/submissions": {"quiz_submissions": [{"id": 1, "attempt": 1, "score": 4, "kept_score": 4, "quiz_points_possible": 5}]},
        f"/api/v1/courses/{c}/discussion_topics": [{"id": 401, "title": "Intro thread", "message": "<p>Say hi</p>", "posted_at": "2024-08-20T00:00:00Z",
                                                   "discussion_subentry_count": 1}],
        f"/api/v1/courses/{c}/discussion_topics/401/view": {"participants": [{"id": 5, "display_name": "Alice"}],
            "view": [{"id": 1, "user_id": 5, "message": "<p>Hi!</p>", "created_at": "2024-08-21T00:00:00Z",
                      "replies": [{"id": 2, "user_id": 5, "message": "<p>Reply</p>"}]}]},
        f"/api/v1/courses/{c}/modules": [{"id": 601, "name": "Week 1", "position": 1, "items": [
            {"id": 701, "type": "Page", "title": "Week 1", "page_url": "week-1"},
            {"id": 702, "type": "File", "title": "lecture1.pdf", "content_id": 1, "indent": 1},
            {"id": 703, "type": "Assignment", "title": "HW1", "content_id": 201},
            {"id": 704, "type": "ExternalUrl", "title": "Docs", "external_url": "https://example.com"}]}],
        f"/api/v1/courses/{c}/enrollments": [{"type": "StudentEnrollment", "grades": {"current_score": 93.5, "current_grade": "A"}}],
        f"/api/v1/courses/{c}/media_objects": [],
    }


class Handler(BaseHTTPRequestHandler):
    R: dict = {}
    FAIL_VIDEO = False   # the gallery video's file returns 404 (to test retrying in a later run)
    FLAVOR_VERSION = "1"
    api_calls: list = []  # Kaltura API calls received ("service.action")
    RATE_CAP = 0  # >0: more than this many API requests at once get Canvas's 403 "Rate Limit Exceeded"
    active = 0
    lock = threading.Lock()
    rejected = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        p = urlparse(self.path)
        q = parse_qs(p.query)
        self.mode = ("token" if self.headers.get("Authorization")
                     else "cookie" if "canvas_session=ok" in (self.headers.get("Cookie") or "") else None)
        if p.path == "/login":  # stands in for the SSO flow: "logging in" sets the session cookie
            page = b"<html><body><h1>Mock login</h1><script>document.cookie='canvas_session=ok; path=/'</script></body></html>"
            return self._send(200, page, "text/html")
        if p.path.startswith("/api/") and self.RATE_CAP:
            with Handler.lock:
                Handler.active += 1
                over = Handler.active > self.RATE_CAP
            try:
                time.sleep(0.03)
                if over:
                    Handler.rejected += 1
                    return self._send(403, b"403 Forbidden (Rate Limit Exceeded)", "text/plain",
                                      {"X-Rate-Limit-Remaining": "0"})
                return self._get_inner(p, q)
            finally:
                with Handler.lock:
                    Handler.active -= 1
        return self._get_inner(p, q)

    def _get_inner(self, p, q):
        if p.path.startswith("/api/") and not self.mode:
            return self._send(401, b'{"status":"unauthenticated","errors":[{"message":"user authorization required"}]}',
                              "application/json")
        if p.path.startswith("/files/") and p.path.endswith("/download"):
            fid = int(p.path.split("/")[2])
            name = {1: "lecture1.pdf", 2: "notes: draft?.txt", 3: "policy.pdf", 501: "MyList.java"}.get(fid, "x")
            return self._send(200, f"content of {name}".encode(), "application/octet-stream")
        if p.path.startswith("/equation_images/"):
            return self._send(200, PNG, "image/png")
        m = re.fullmatch(r"/api/v1/courses/(\d+)/discussion_topics", p.path)
        if m and q.get("only_announcements"):
            c = m.group(1)
            return self._json([{"id": 402, "title": "Welcome!", "message": f'<p>Syllabus <a href="/courses/{c}/assignments/syllabus">here</a></p>',
                                "posted_at": "2024-08-19T00:00:00Z", "author": {"display_name": "Prof. X"}}])
        if re.fullmatch(r"/api/v1/courses/\d+/discussion_topics/402/view", p.path):
            return self._json({"participants": [], "view": []})
        port = self.server.server_address[1]
        # ---- Media Gallery (Kaltura KAF over LTI)
        if p.path == "/api/v1/courses/101/external_tools/sessionless_launch":
            if self.mode == "cookie":  # what real Canvas does for browser sessions
                return self._send(403, b'{"status":"unauthorized"}', "application/json")
            return self._json({"url": f"{kaf(port)}/hosted/lti/launch?sessionless=1"})
        if p.path == "/courses/101/external_tools/555":
            if self.mode != "cookie":
                return self._send(302, b"", "text/html", {"Location": "/login"})
            form = (f'<form action="{kaf(port)}/hosted/lti/launch" method="POST" target="tool_content" id="tool_form">'
                    '<input type="hidden" name="lti_message_type" value="basic-lti-launch-request">'
                    '<input type="hidden" name="context_id" value="ctx101">'
                    '<input type="hidden" name="oauth_signature" value="sig"></form>'
                    '<iframe name="tool_content"></iframe><script>document.getElementById("tool_form").submit()</script>')
            return self._send(200, form.encode(), "text/html")
        if p.path == "/hosted/lti/launch":
            return self._send(302, b"", "text/html", {"Location": "/hosted/index/course-gallery"})
        if p.path == "/hosted/index/course-gallery":  # GT: a JS redirect with JSON-escaped slashes
            page = '<html><script>if (x) {} else { window.location.href = "\\/channel\\/101\\/777"; }</script></html>'
            return self._send(200, page.encode(), "text/html")
        if p.path == "/channel/101/777":  # React page: entries load via the API; several KSs on the page
            cfg = json.dumps({"ks": KS_LIMITED, "partnerId": "2019031", "serviceUrl": f"http://kaltura.localhost:{port}",
                              "categories": {"rootGalleryCategoryId": "999"}, "player": {"ks": KS},
                              "entries": [{"id": ENTRY, "name": "Lecture 1", "mediaType": 1, "duration": 10},
                                          {"id": YT_ENTRY, "name": "Guest lecture", "mediaType": 1, "duration": 60}]})
            page = f'<html><script>var kConfig = {cfg};</script></html>'
            return self._send(200, page.encode(), "text/html")
        if p.path == f"/media/{ENTRY}.mp4":
            if Handler.FAIL_VIDEO:
                return self._send(404, b"gone", "text/html")
            return self._send_ranged(MP4, "video/mp4")
        if p.path == f"/media_objects/{CANVAS_MEDIA}/info":
            return self._json({"media_id": CANVAS_MEDIA, "title": "Recording.mp4", "media_sources": [
                {"url": f"http://{self.headers['Host']}/media_objects/{CANVAS_MEDIA}/redirect", "fileExt": "mp4", "bitrate": "1"}]})
        if p.path == f"/media_objects/{CANVAS_MEDIA}/redirect":
            return self._send(200, MP4, "video/mp4")
        if p.path == f"/api/v1/media_objects/{CANVAS_MEDIA}/media_tracks":
            return self._json([{"locale": "en", "kind": "subtitles", "content": SRT.decode()}])
        if p.path == "/captions/en.srt":
            return self._send(200, SRT, "text/plain")
        data = self.R.get(p.path)
        if data is None:
            return self._send(404, b'{"errors":[{"message":"not found"}]}', "application/json")
        # Exercise pagination on the pages listing.
        if p.path.endswith("/pages") and isinstance(data, list):
            page = int(q.get("page", ["1"])[0])
            chunk = data[page - 1: page]
            hdr = {}
            if page < len(data):
                hdr["Link"] = f'<http://{self.headers["Host"]}{p.path}?page={page + 1}&per_page=1>; rel="next"'
            return self._json(chunk, hdr)
        return self._json(data)

    def do_POST(self):
        p = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
        port = self.server.server_address[1]
        if p.path == "/hosted/lti/launch":
            ok = form.get("context_id") == "ctx101" and form.get("oauth_signature")
            return self._send(302 if ok else 400, b"", "text/html", {"Location": "/hosted/index/course-gallery"})
        m = re.fullmatch(r"/api_v3/service/(\w+)/action/(\w+)", p.path)
        if not m:
            return self._send(404, b"", "text/plain")
        if form.get("ks") == KS_LIMITED:
            return self._json_plain({"objectType": "KalturaAPIException", "message": "Invalid actions limit"})
        if form.get("ks") != KS:
            return self._json_plain({"objectType": "KalturaAPIException", "message": "Invalid KS"})
        svc, act = m.groups()
        Handler.api_calls.append(f"{svc}.{act}")
        entry = {"id": ENTRY, "name": "Lecture 1", "mediaType": 1, "duration": 10, "partnerId": 2019031,
                 "createdAt": 1725000000, "type": "1", "objectType": "KalturaMediaEntry"}
        if form.get("entryId") == YT_ENTRY:
            entry = {"id": YT_ENTRY, "name": "Guest lecture", "mediaType": 1, "partnerId": 2019031, "createdAt": 1725000000,
                     "type": "externalMedia.externalMedia", "externalSourceType": "YouTube", "referenceId": "yt123",
                     "objectType": "KalturaExternalMediaEntry"}
        api = {
            ("category", "list"): {"objects": [{"id": 777, "name": "ctx101"}]},
            # Like GT: the page's KS can't list the course category (entries come from the page JSON)
            ("media", "list"): {"objects": [] if form.get("filter:categoryAncestorIdIn") == "777"
                                else [dict(entry, id="1_othercrs", name="Other course")]},  # root-category trap
            ("category", "get"): {"id": 777, "entriesCount": 3},  # one more than students can see
            ("baseEntry", "get"): entry,
            ("flavorAsset", "list"): {"objects": [{"id": "0_f1", "status": 2, "fileExt": "mp4", "height": 720, "bitrate": 900,
                                                   "version": Handler.FLAVOR_VERSION}]},
            ("flavorAsset", "getUrl"): f"http://kaltura.localhost:{port}/media/{ENTRY}.mp4",
            ("caption_captionAsset", "list"): {"objects": [{"id": "0_c1", "label": "English"}]},
            ("caption_captionAsset", "getUrl"): f"http://kaltura.localhost:{port}/captions/en.srt",
        }.get((svc, act), {"objectType": "KalturaAPIException", "message": "forbidden"})
        return self._json_plain(api)

    def _json_plain(self, data):
        self._send(200, json.dumps(data).encode(), "application/json")

    def _json(self, data, headers=None):
        body = json.dumps(data).encode()
        if getattr(self, "mode", None) == "cookie":
            body = b"while(1);" + body  # Canvas does this for cookie-authenticated API calls
        self._send(200, body, "application/json", headers)

    def _send_ranged(self, body, ctype):
        m = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
        if m and int(m.group(1)) < len(body):
            start = int(m.group(1))
            Handler.ranged += 1
            return self._send(206, body[start:], ctype, {"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"})
        return self._send(200, body, ctype)

    ranged = 0

    def _send(self, code, body, ctype, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)


def start(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    Handler.R = routes(base)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, base


if __name__ == "__main__":
    srv, base = start(8765)
    print("Mock Canvas at", base)
    threading.Event().wait()


def patch_offline() -> None:
    """Keep tests off the internet: fake Kaltura hosts -> this server, no YouTube, no ffmpeg."""
    import shutil
    import socket
    from pathlib import Path

    gai = socket.getaddrinfo

    def fake(host, *a, **kw):
        h = str(host)
        if h.endswith("kaltura.localhost") or h.endswith("kaltura.com"):
            h = "127.0.0.1"  # (cdnapisec.kaltura.com over https then fails fast: no TLS here)
        return gai(h, *a, **kw)

    socket.getaddrinfo = fake
    from canvas_downloader import kaltura

    def fake_youtube(video_id, stem: Path):
        out = stem.parent / (stem.name + ".mp4")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(MP4)
        return out

    kaltura.youtube_download = fake_youtube
    which = shutil.which
    kaltura.shutil.which = lambda name, *a, **kw: None if name == "ffmpeg" else which(name, *a, **kw)
