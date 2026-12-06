"""Networks the bot can post to. Add a network by adding a Poster subclass.

Each poster is enabled only when its credentials are in the environment:

- Mastodon: ``MASTODON_INSTANCE_URL`` and ``MASTODON_ACCESS_TOKEN`` (scope ``write:statuses``)
- Bluesky: ``BLUESKY_HANDLE`` and ``BLUESKY_APP_PASSWORD`` (optional ``BLUESKY_SERVICE``)

X is not built yet: its API charges per post. A future ``XPoster`` only needs ``post()``.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
from datetime import UTC, datetime

URL = re.compile(r"https?://[^\s)]+")
HASHTAG = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_]*)")


def _request(url: str, *, data: bytes | None = None, headers: dict | None = None,
             timeout: int = 30) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


class Poster:
    name = "base"

    def post(self, text: str) -> str:
        """Publish text and return a URL or id for the new post."""
        raise NotImplementedError


class DryRunPoster(Poster):
    name = "dry-run"

    def __init__(self):
        self.sent: list[str] = []

    def post(self, text: str) -> str:
        self.sent.append(text)
        return f"dry-run-{len(self.sent)}"


class MastodonPoster(Poster):
    name = "mastodon"

    def __init__(self, instance_url: str, access_token: str, visibility: str = "public"):
        self.instance_url = instance_url.rstrip("/")
        self.access_token = access_token
        self.visibility = visibility

    def post(self, text: str) -> str:
        data = urllib.parse.urlencode(
            {"status": text, "visibility": self.visibility, "language": "en"}).encode()
        result = _request(
            f"{self.instance_url}/api/v1/statuses",
            data=data,
            headers={
                "Authorization": f"Bearer {self.access_token}",
                # Mastodon drops a repeat of the same key for an hour, so a retried run
                # cannot double-post.
                "Idempotency-Key": hashlib.sha256(text.encode()).hexdigest(),
            },
        )
        return result.get("url") or str(result.get("id", ""))


def bluesky_facets(text: str) -> list[dict]:
    """Make links and hashtags clickable. Bluesky indexes facets by UTF-8 byte offsets."""
    facets = []

    def span(start: int, end: int) -> dict:
        return {"byteStart": len(text[:start].encode()), "byteEnd": len(text[:end].encode())}

    for match in URL.finditer(text):
        uri = match.group(0).rstrip(".,;:!?…")
        facets.append({
            "index": span(match.start(), match.start() + len(uri)),
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
        })
    for match in HASHTAG.finditer(text):
        facets.append({
            "index": span(match.start(), match.end()),
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": match.group(1)}],
        })
    return facets


class BlueskyPoster(Poster):
    name = "bluesky"

    def __init__(self, handle: str, app_password: str, service: str = "https://bsky.social"):
        self.handle = handle.lstrip("@")
        self.app_password = app_password
        self.service = service.rstrip("/")
        self._session: dict | None = None

    def _login(self) -> dict:
        if self._session is None:
            self._session = _request(
                f"{self.service}/xrpc/com.atproto.server.createSession",
                data=json.dumps({"identifier": self.handle,
                                 "password": self.app_password}).encode(),
                headers={"Content-Type": "application/json"},
            )
        return self._session

    def post(self, text: str) -> str:
        session = self._login()
        record = {
            "$type": "app.bsky.feed.post",
            "text": text,
            "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "langs": ["en"],
        }
        if facets := bluesky_facets(text):
            record["facets"] = facets
        result = _request(
            f"{self.service}/xrpc/com.atproto.repo.createRecord",
            data=json.dumps({"repo": session["did"], "collection": "app.bsky.feed.post",
                             "record": record}).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {session['accessJwt']}"},
        )
        rkey = result.get("uri", "").rsplit("/", 1)[-1]
        return f"https://bsky.app/profile/{self.handle}/post/{rkey}" if rkey else ""


def posters_from_env(env: dict) -> list[Poster]:
    posters: list[Poster] = []
    if env.get("MASTODON_INSTANCE_URL") and env.get("MASTODON_ACCESS_TOKEN"):
        posters.append(MastodonPoster(env["MASTODON_INSTANCE_URL"], env["MASTODON_ACCESS_TOKEN"]))
    if env.get("BLUESKY_HANDLE") and env.get("BLUESKY_APP_PASSWORD"):
        posters.append(BlueskyPoster(env["BLUESKY_HANDLE"], env["BLUESKY_APP_PASSWORD"],
                                     env.get("BLUESKY_SERVICE") or "https://bsky.social"))
    return posters
