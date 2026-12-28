"""Canonical bytes and content digests.

Every durable record is hashed over its canonical JSON form so the same logical
object always produces the same digest. Foundation of the ledger, spec/approval
binding, and artifact addressing.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

GENESIS_HASH = "sha256:genesis"


def clean_text(value: Any) -> Any:
    """Text from outside, also inside lists and mappings, with a replacement for each half of a character that UTF-8 lacks.
    JSON can carry one ("\\ud800") and so can a command line, but the ledger cannot store it."""
    if isinstance(value, str):
        return re.sub("[\ud800-\udfff]", "\ufffd", value)
    if isinstance(value, list):
        return [clean_text(v) for v in value]
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v) for k, v in value.items()}
    return value


def canonical_bytes(obj: Any) -> bytes:
    """Deterministic JSON bytes: sorted keys, no insignificant whitespace."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def digest(obj: Any) -> str:
    """Return a prefixed SHA-256 digest of the canonical form of ``obj``."""
    return "sha256:" + hashlib.sha256(canonical_bytes(obj)).hexdigest()


def digest_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_file(path: str | "os.PathLike[str]") -> str:
    """Content-address a file by its bytes."""
    import os

    with open(os.fspath(path), "rb") as fh:
        return "sha256:" + hashlib.sha256(fh.read()).hexdigest()
