"""Append-only, hash-chained audit log with redaction.

Each event stores the hash of the previous one, so any edit or deletion breaks
the chain and `verify_chain` reports where.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SENSITIVE_KEY = re.compile(r"(secret|password|passwd|token|credential|session_key|access_key|private_key|signature)", re.I)
SENSITIVE_VALUE = [
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*\S+"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]
REDACTED = "[REDACTED]"


def redact(value: Any) -> Any:
    """Recursively redact secret-looking keys and values."""
    if isinstance(value, dict):
        return {k: (REDACTED if SENSITIVE_KEY.search(str(k)) else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        for pattern in SENSITIVE_VALUE:
            value = pattern.sub(REDACTED, value)
        return value
    return value


GENESIS = "0" * 64


def event_hash(prev_hash: str, seq: int, at: str, task_id: str | None, actor: str, kind: str, detail: dict) -> str:
    body = json.dumps(
        {"prev": prev_hash, "seq": seq, "at": at, "task_id": task_id, "actor": actor, "kind": kind, "detail": detail},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(body.encode()).hexdigest()
