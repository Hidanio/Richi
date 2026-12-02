"""Workspace UUIDs, canonical request digests and bounded destination receipts."""

import hashlib
import json
import uuid

from . import output
from .errors import ArtifactError


def valid_uuid(value):
    try:
        u = uuid.UUID(value)
        return str(u) == value and u.version == 4
    except (ValueError, AttributeError, TypeError):
        return False


def destination_receipt(result, budget):
    length = len(output.rendered(result))
    if length > 100000:
        raise ArtifactError("limit_exceeded", "Choose a shorter destination path")
    if length > budget:
        raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=length)
    return result


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()
