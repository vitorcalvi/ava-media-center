"""Disposable, offline HTTP source serving paginated metadata and synthetic MP4s."""

from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import time
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import parse_qs, urlsplit


MEDIA = Path(tempfile.mkdtemp(prefix="ava-mock-"))
COLORS = {"A": "red", "B": "green", "C": "blue", "Single": "yellow",
          "Mixed_2": "purple", "Partial": "orange", "Slow": "cyan", "SlowRestart": "white", "IndexRetry": "pink"}
for ident, color in COLORS.items():
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        f"color=c={color}:s=96x64:r=10:d=0.5", "-c:v", "libx264", "-threads", "1",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(MEDIA / f"{ident}.mp4"),
    ], check=True)


def post(code, video=True):
    return {"shortcode": code, "typename": "GraphVideo" if video else "GraphImage",
            "is_video": video, "video_url": f"https://video.cdninstagram.com/{code}.mp4"}


REQUESTS = Counter()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200, content_type="application/json"):
        payload = json.dumps(body).encode() if content_type == "application/json" else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path.strip("/").split("/")
        REQUESTS[parsed.path] += 1
        if path == ["stats"]:
            return self.reply(dict(REQUESTS))
        if path == ["health"]:
            return self.reply({"ready": True})
        if path[0] == "media" and len(path) == 2:
            ident = path[1].removesuffix(".mp4")
            if ident in COLORS:
                return self.reply((MEDIA / f"{ident}.mp4").read_bytes(), content_type="video/mp4")
        if len(path) == 2 and path[0] == "post":
            if path[1] == "Mixed":
                return self.reply({"shortcode": "Mixed", "typename": "GraphSidecar", "is_video": False,
                                   "nodes": [post("Photo", False), post("Mixed_2")]})
            if path[1] == "Photo":
                return self.reply(post("Photo", False))
            if path[1] in COLORS:
                return self.reply(post(path[1]))
        if len(path) == 3 and path[0] == "profile":
            profile, scope = path[1:]
            page = int(parse_qs(parsed.query).get("page", ["1"])[0])
            if profile == "fixture":
                if scope == "posts":
                    return self.reply({"items": [post("A"), post("Photo", False)] if page == 1 else [post("B")],
                                       "next": 2 if page == 1 else None})
                return self.reply({"items": [post("B"), post("C")], "next": None})
            if profile in {"slow", "slow_restart"}:
                if scope == "reels":
                    return self.reply({"items": [], "next": None})
                if page == 1:
                    return self.reply({"items": [post("Slow" if profile == "slow" else "SlowRestart")], "next": 2})
                time.sleep(3)
                return self.reply({"items": [post("B")], "next": None})
            if profile == "blocked":
                if page == 1:
                    return self.reply({"items": [post("Partial")], "next": 2})
                return self.reply({"error": "Source throttled"}, 429)
            if profile == "loginwall":
                return self.reply({"error": "Login required"}, 401)
        return self.reply({"error": "Missing fixture"}, 404)


ThreadingHTTPServer(("0.0.0.0", int(os.getenv("AVA_FIXTURE_PORT", "8090"))), Handler).serve_forever()
