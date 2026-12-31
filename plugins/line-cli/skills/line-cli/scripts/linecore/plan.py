"""The fingerprint that binds a user's approval to exactly what will be done (stdlib only)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def plan_digest(payload: Mapping[str, Any]) -> str:
    """12 hex digits of the SHA-256 of ``payload`` as canonical JSON (key order is irrelevant).

    Changing the serialisation changes every plan hash, so keep it as it is.
    """
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]
