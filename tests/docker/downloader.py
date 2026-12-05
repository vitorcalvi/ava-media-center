"""Test-only adapter injection. Production has no mock URL or disable-security flag.

The metadata adapter follows actual HTTP pages; the byte adapter streams actual
synthetic MP4 responses. The real collector, validator, staging, queue, publisher,
scanner and authenticated API are used unchanged.
"""

from contextlib import nullcontext
import json
import runpy
import sys
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen

sys.path.insert(0, "/app")
import instagram_source

BASE = "http://mock-source:8090"


class InstaloaderException(Exception):
    pass


class AbortDownloadException(Exception):
    pass


def metadata(path):
    try:
        with urlopen(BASE + path, timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        raise AbortDownloadException(str(exc.code)) from None


class Post:
    def __init__(self, value):
        self.__dict__.update(value)

    def get_sidecar_nodes(self):
        return [Post(n) for n in self.nodes]

    @classmethod
    def from_shortcode(cls, context, shortcode):
        return cls(metadata("/post/" + shortcode))


class Profile:
    is_private = False

    def __init__(self, username):
        self.username = username

    @classmethod
    def from_username(cls, context, username):
        return cls(username)

    def pages(self, scope):
        page = 1
        while page is not None:
            response = metadata(f"/profile/{self.username}/{scope}?page={page}")
            for value in response["items"]:
                yield Post(value)
            page = response["next"]

    def get_posts(self):
        return self.pages("posts")

    def get_reels(self):
        return self.pages("reels")


class Loader:
    def __init__(self, **kwargs):
        self.context = SimpleNamespace(_session=SimpleNamespace(trust_env=True))

    def close(self):
        pass


def fetch(url, ingest, item, source, deadline):
    # The source URL is still normalized by the real collector. Only these test
    # fixture IDs can be fetched, and the fixture network has no external route.
    if item not in {"A", "B", "C", "Single", "Mixed_2", "Partial", "Slow", "SlowRestart", "IndexRetry"}:
        raise ValueError("Unknown test fixture")
    with urlopen(BASE + "/media/" + item + ".mp4", timeout=10) as response:
        return ingest(item, instagram_source._MediaStream(response, deadline), source)


sys.modules["instaloader"] = SimpleNamespace(
    Instaloader=Loader, Profile=Profile, Post=Post,
    exceptions=SimpleNamespace(InstaloaderException=InstaloaderException,
                               AbortDownloadException=AbortDownloadException),
)
# The production network guard intentionally rejects the isolated fixture IP.
# Explicit monkeypatching is confined to this separately mounted test bootstrap.
instagram_source._network_guard = lambda *a, **k: nullcontext()
instagram_source._fetch = fetch
if __name__ == "__main__":
    runpy.run_path("/app/web_worker.py", run_name="__main__")
