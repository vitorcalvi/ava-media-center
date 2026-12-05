"""Best-effort anonymous discovery for a profile authorized for import."""

from http.client import HTTPException
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PROFILE = re.compile(r"[a-zA-Z0-9._]{1,30}\Z")
SHORTCODE = re.compile(r"[a-zA-Z0-9_-]{1,32}\Z")
CDNS = (".cdninstagram.com", ".fbcdn.net")
DENIED = {401, 403, 429}
MAX_CANDIDATES = 5000
MAX_POSTS = 10000
TIMEOUT = 20
WALL_SECONDS = 3600


def _allowed(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname is not None
                and parsed.hostname.endswith(CDNS) and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None)
    except (TypeError, ValueError):
        return False


class _CDNRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise ValueError("CDN redirected to a disallowed URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _MediaStream:
    def __init__(self, response, deadline):
        self.response = response
        self.deadline = deadline
        self.total = 0
        length = response.headers.get("Content-Length")
        self.expected = int(length) if length is not None else None
        if self.expected is not None and not 0 < self.expected <= 2 * 1024 ** 3:
            raise ValueError("Invalid or oversized media response")

    def read(self, size):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("Run time budget reached")
        try:
            chunk = self.response.read(size)
        except (OSError, HTTPException) as exc:
            raise URLError(type(exc).__name__) from None
        self.total += len(chunk)
        if not chunk and self.expected is not None and self.total != self.expected:
            raise ValueError("Incomplete media response")
        return chunk


def _fetch(url, ingest, item, source, deadline):
    if not _allowed(url):
        raise ValueError("Media URL is not on an allowed HTTPS CDN")
    opener = build_opener(ProxyHandler({}), _CDNRedirect())
    with opener.open(Request(url, headers={"Accept-Encoding": "identity"}), timeout=TIMEOUT) as response:
        if not _allowed(response.geturl()) or response.status != 200:
            raise ValueError("Unexpected media response")
        ingest(item, _MediaStream(response, deadline), source)


def _status(exc):
    if isinstance(exc, HTTPError):
        return exc.code
    if type(exc).__name__ in {"LoginRequiredException", "PrivateProfileNotFollowedException"}:
        return 401
    if type(exc).__name__ == "TooManyRequestsException":
        return 429
    # Instaloader wraps request failures; use the status for control flow only.
    match = re.search(r"\b(401|403|429)\b", str(exc))
    return int(match[1]) if match else None


def _candidates(post, shortcode):
    if post.typename == "GraphSidecar":
        for number, item in enumerate(post.get_sidecar_nodes(), 1):
            if item.is_video:
                yield f"{shortcode}_{number}", item.video_url
    elif post.is_video:
        yield shortcode, post.video_url


def collect_instagram(profile, ingest, limits):
    """Return partial on any blocked source, item failure, or planned run limit."""
    if not isinstance(profile, str) or not PROFILE.fullmatch(profile):
        raise ValueError("Invalid Instagram profile name")
    if not isinstance(limits, int) or limits < 0:
        raise ValueError("Invalid candidate limit")
    import instaloader

    abort_error = instaloader.exceptions.AbortDownloadException
    source_errors = (instaloader.exceptions.InstaloaderException, abort_error)
    # Instaloader indexes Instagram JSON directly; a login wall or throttle page
    # without the expected fields surfaces as one of these instead of its own errors.
    malformed = (KeyError, TypeError, IndexError)
    WALL = "Unexpected response from Instagram (likely login wall or throttling)"
    limit = min(limits or MAX_CANDIDATES, MAX_CANDIDATES)
    loader = instaloader.Instaloader(quiet=True, request_timeout=TIMEOUT,
                                    max_connection_attempts=1, fatal_status_codes=sorted(DENIED),
                                    iphone_support=False)
    deadline = time.monotonic() + WALL_SECONDS
    seen = set()
    errors = []
    warnings_omitted = 0
    post_count = 0

    def record(scope, message):
        nonlocal warnings_omitted
        if len(errors) < 100:
            errors.append({"scope": scope, "error": message})
        else:
            warnings_omitted += 1

    def result():
        if warnings_omitted:
            errors.append({"scope": "run", "error": f"{warnings_omitted} additional errors omitted"})
        return {"seen": len(seen), "errors": errors, "coverage": "partial" if errors else "best_effort"}

    def source_error(scope, exc):
        status = _status(exc)
        record(scope, f"Access unavailable (HTTP {status})" if status in DENIED else type(exc).__name__)
        return status in DENIED or isinstance(exc, abort_error)

    try:
        account = instaloader.Profile.from_username(loader.context, profile)
        if account.is_private:
            record("profile", "Profile is not available anonymously; use a supplied export")
            return result()
    except source_errors as exc:
        source_error("profile", exc)
        return result()
    except malformed:
        record("profile", WALL)
        return result()

    for scope, prefix, method in (("posts", "p", "get_posts"), ("reels", "reel", "get_reels")):
        try:
            for post in getattr(account, method)():
                post_count += 1
                if post_count > MAX_POSTS or time.monotonic() >= deadline:
                    record(scope, "Enumeration safety limit reached")
                    return result()
                try:
                    shortcode = post.shortcode
                    if not isinstance(shortcode, str) or not SHORTCODE.fullmatch(shortcode):
                        record(scope, "Invalid source item ID")
                        continue
                    for item, url in _candidates(post, shortcode):
                        if item in seen:
                            continue
                        if len(seen) >= limit or time.monotonic() >= deadline:
                            record(scope, "Candidate or run time limit reached")
                            return result()
                        seen.add(item)
                        try:
                            _fetch(url, ingest, item, f"https://www.instagram.com/{prefix}/{shortcode}/", deadline)
                        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
                            if source_error(item, exc):
                                return result()
                except source_errors as exc:
                    if source_error(scope, exc):
                        return result()
                except malformed:
                    record(scope, "Unexpected item metadata from Instagram")
        except source_errors as exc:
            if source_error(scope, exc):
                return result()
        except malformed:
            record(scope, WALL)
            return result()
    return result()
