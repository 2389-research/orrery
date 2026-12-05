# ABOUTME: Read an agent-tubes lake: list bundle receipts and fetch a bundle's raw lines.
# ABOUTME: Parses `<envelope JSON>\t<raw line>` frames, rejoining split lines and checking hashes.
"""The lake stores raw agent log lines (Claude Code, Codex, pi) uploaded by opted-in people.

A bundle is one upload. It mixes several streams (a stream is one log file on one machine),
and one stream's lines are spread over many bundles. Orrery never stores bundle bytes: it
keeps which bundles hold which session (see sync_tubes) and fetches them again by digest.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

USER_AGENT = "orrery-tubes/1"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


class LakeAuthError(RuntimeError):
    """The lake rejected the token (401/403). Retrying won't help; stop the pass."""


class LakePermanentError(RuntimeError):
    """A bundle no retry can fix (gone, malformed, over the size cap)."""


@dataclass
class Receipt:
    digest: str
    uploader: str
    agent: str
    host: str
    first_ts: int
    last_ts: int
    bytes: int
    quarantine: bool = False


@dataclass
class Frame:
    s: str        # stream id: sha256(agent|host|path), one log file on one machine
    g: int        # generation: bumps when the file is truncated or rewritten
    o: int        # zero-based line index within the stream
    t: int        # line timestamp, unix ms
    h: str        # first 16 hex of sha256(whole line)
    raw: bytes    # the original line


def line_hash(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


def parse_bundle(data: bytes) -> tuple[list[Frame], int]:
    """Split a bundle body into frames. Returns (frames, unmergeable).

    Split on the FIRST tab only: the raw line may contain tabs. A line longer than the
    uploader's cap arrives as p>1 consecutive parts repeating (s,g,o) and the whole line's
    hash; the lake guarantees a part group never spans bundles, so parts are joined here and
    checked against h. An incomplete or interleaved group, or a hash mismatch, is dropped and
    counted as unmergeable (a broken upload no retry repairs).
    """
    if data.startswith(_ZSTD_MAGIC):
        raise LakePermanentError("bundle is zstd-compressed; expected the raw endpoint's plain body")
    frames: list[Frame] = []
    unmergeable = 0
    pend: Frame | None = None
    pend_parts = pend_want = 0
    for line in data.split(b"\n"):
        if not line:
            continue
        tab = line.find(b"\t")
        if tab < 0:
            raise LakePermanentError("frame without envelope separator")
        try:
            e = json.loads(line[:tab])
        except ValueError as exc:
            raise LakePermanentError(f"frame envelope: {exc}") from exc
        raw = line[tab + 1:]
        s, g, o, t, h, p = e.get("s", ""), int(e.get("g", 0)), int(e.get("o", 0)), \
            int(e.get("t", 0)), e.get("h", ""), int(e.get("p", 0) or 0)
        if p <= 1:
            if pend is not None:  # a whole line mid-group: the group can never complete
                unmergeable += 1
                pend = None
            frames.append(Frame(s, g, o, t, h, bytes(raw)))
            continue
        if pend is not None and (pend.s, pend.g, pend.o) != (s, g, o):
            unmergeable += 1
            pend = None
        if pend is None:
            pend = Frame(s, g, o, t, h, b"")
            pend_parts, pend_want = 0, p
        pend.raw += raw
        pend_parts += 1
        if pend_parts == pend_want:
            if not pend.h or line_hash(pend.raw) == pend.h:
                frames.append(pend)
            else:
                unmergeable += 1
            pend = None
    if pend is not None:
        unmergeable += 1
    return frames, unmergeable


class LakeClient:
    """Minimal HTTP client for the lake's read API (stdlib only, like meridian_reader)."""

    def __init__(self, server: str, token: str, timeout: float = 180.0,
                 max_bytes: int = 64 << 20, sleep=time.sleep):
        if not server.startswith("https://") and not server.startswith(("http://localhost",
                                                                         "http://127.0.0.1")):
            raise ValueError("lake server must be https (or loopback http)")
        self.server = server.rstrip("/")
        self._token = token
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._sleep = sleep

    def _get(self, path: str) -> bytes:
        last: Exception | None = None
        for attempt in range(6):
            req = urllib.request.Request(self.server + path, headers={
                "Authorization": f"Bearer {self._token}", "User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read(self.max_bytes + 1)
                if len(body) > self.max_bytes:
                    raise LakePermanentError(f"lake {path}: body over the {self.max_bytes}-byte cap")
                return body
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise LakeAuthError(f"lake rejected the token (HTTP {e.code})") from None
                if e.code in (408, 429) or e.code >= 500:
                    last = RuntimeError(f"lake {path}: HTTP {e.code}")
                else:  # 404 (gone) and other client errors: retrying won't help
                    raise LakePermanentError(f"lake {path}: HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = e
            self._sleep(2 ** attempt)
        raise RuntimeError(f"lake {path}: giving up after retries: {last}")

    def list_since(self, since_ms: int | None) -> list[Receipt]:
        """All receipts whose last_ts >= since_ms, ordered as the lake returns them."""
        out: list[Receipt] = []
        cursor = None
        while True:
            q = {"limit": "1000"}
            if since_ms:
                q["since"] = str(since_ms)
            if cursor:
                q["cursor"] = cursor
            page = json.loads(self._get("/v1/bundles?" + urllib.parse.urlencode(q)))
            for b in page.get("bundles") or []:
                out.append(Receipt(digest=b["digest"], uploader=b.get("uploader", ""),
                                   agent=b.get("agent", ""), host=b.get("host", ""),
                                   first_ts=int(b.get("first_ts") or 0), last_ts=int(b.get("last_ts") or 0),
                                   bytes=int(b.get("bytes") or 0), quarantine=bool(b.get("quarantine"))))
            cursor = page.get("next_cursor")
            if not cursor:
                return out

    def raw(self, digest: str) -> bytes:
        return self._get(f"/v1/bundles/{urllib.parse.quote(digest, safe='')}/raw")
