"""Remote canonicalization (spec v1 §4).

Every accepted form of a GitHub remote becomes one string, `github.com/<owner>/<name>`, lowercase,
without `.git`. Credentials embedded in a URL are dropped while parsing and never appear in a result
or an error message; `redact()` is the only way a raw URL may be shown.
"""
from __future__ import annotations

import dataclasses
import re

# all matched with fullmatch(): `$` would also accept a trailing newline in Python
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
_SCP = re.compile(r"(?P<user>[A-Za-z0-9._-]+)@(?P<host>[^:/\s]+):(?P<path>[^\s]+)")
_URL = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*)://(?:(?P<userinfo>[^@/\s]*)@)?(?P<host>[^:/\s?#]+)(?::(?P<port>[0-9]+))?(?P<path>/[^\s]*)?")
_ALLOWED = {("https", 443), ("ssh", 22)}


class RemoteError(ValueError):
    """A remote that is not a supported GitHub repository. Messages never contain credentials."""


@dataclasses.dataclass(frozen=True)
class Remote:
    owner: str
    name: str

    @property
    def canonical(self) -> str:
        return f"github.com/{self.owner}/{self.name}"


def redact(url: str) -> str:
    """The URL with any userinfo replaced, for messages (scp-style `git@host:` is kept: no secret)."""
    url = url or ""
    m = _URL.fullmatch(url)
    if m:
        if m.group("userinfo") is None:
            return url
        port = f":{m.group('port')}" if m.group("port") else ""
        return f"{m.group('scheme')}://***@{m.group('host')}{port}{m.group('path') or ''}"
    s = _SCP.fullmatch(url)
    if s and s.group("user") != "git":
        return f"***@{s.group('host')}:{s.group('path')}"
    if "@" in url and not s:
        return "<redacted>"
    return url


def canonical_remote(url: str) -> Remote:
    if not isinstance(url, str) or not url:
        raise RemoteError("empty remote")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7f for ch in url):
        raise RemoteError("remote contains whitespace or control characters")
    m = _URL.fullmatch(url)
    if m:
        scheme, host, port = m.group("scheme"), m.group("host").lower(), m.group("port")
        if scheme not in ("https", "ssh"):
            raise RemoteError(f"unsupported remote scheme '{scheme}' (only https and ssh to github.com)")
        port_n = int(port) if port else (443 if scheme == "https" else 22)
        if (scheme, port_n) not in _ALLOWED:
            raise RemoteError(f"unsupported port {port_n} for {scheme}")
        path = m.group("path") or ""
    else:
        s = _SCP.fullmatch(url)
        if not s or "://" in url:
            raise RemoteError("unsupported remote form (expected https://github.com/<owner>/<name>, "
                              "ssh://git@github.com/<owner>/<name> or git@github.com:<owner>/<name>)")
        host, path = s.group("host").lower(), "/" + s.group("path")
    if host != "github.com":
        raise RemoteError(f"unsupported remote host '{host}' (only github.com)")
    if any(c in path for c in "?#%\\"):
        raise RemoteError("remote path has a query, fragment or escape")
    parts = path.strip("/").split("/")
    if len(parts) != 2:
        raise RemoteError("remote path must be exactly <owner>/<name>")
    owner, name = parts
    if name.endswith(".git"):
        name = name[: -len(".git")]
    if not _OWNER.fullmatch(owner):
        raise RemoteError("invalid repository owner")
    if not _NAME.fullmatch(name) or name in (".", "..") or name.endswith(".git"):
        raise RemoteError("invalid repository name")
    return Remote(owner.lower(), name.lower())
