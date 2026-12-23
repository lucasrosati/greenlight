"""Opaque identifiers and UTC timestamps (spec v1 §4)."""
from __future__ import annotations

import datetime
import os
import time

_CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"


def _ulid_like() -> str:
    """26 lowercase Crockford base32 characters: 48 bits of milliseconds + 80 random bits."""
    n = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(_CROCKFORD[(n >> (5 * i)) & 31] for i in reversed(range(26)))


def new_project_id() -> str:
    return "prj_" + _ulid_like()


def new_operation_id() -> str:
    return "bop_" + _ulid_like()


def new_run_id() -> str:
    return "run_" + _ulid_like()


def now(after=0) -> str:
    """This moment, or `after` seconds from it. As text, the later of two is also the greater."""
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=after)).strftime("%Y-%m-%dT%H:%M:%SZ")
