"""Workspace-local aliases for exact, canonical artifact URIs."""

import base64
import hashlib
import re

from . import artifact_objects as objects
from .artifact_workspace import metadata
from .errors import ArtifactError


PREFIX = "ra:"
KEY_PREFIX = "artifact_short:v1:"
TOKEN_LENGTHS = (16, 20, 24, 28, 32, 36, 40, 43)


def is_short(uri):
    return uri.startswith(PREFIX)


def is_token(uri):
    token = uri[len(PREFIX):]
    return is_short(uri) and len(token) in TOKEN_LENGTHS and re.fullmatch(r"[a-zA-Z0-9_-]+", token) is not None


def _fingerprint(uri):
    digest = hashlib.sha256(uri.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _registered(conn, token):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (KEY_PREFIX + token,)).fetchone()
    if row is None:
        return None
    uri = row[0]
    if (not isinstance(uri, str) or not uri.startswith("richi://artifact/")
            or not _fingerprint(uri).startswith(token)):
        raise ArtifactError("integrity_error", "Stored short link does not match its target")
    return uri


def _parse_stored_target(target, store):
    try:
        entity, uid, path = objects.parse(target, store)
    except ArtifactError as exc:
        raise ArtifactError("integrity_error", "Stored short link target is invalid") from exc
    if objects.address(store, entity, uid, path) != target:
        raise ArtifactError("integrity_error", "Stored short link target is not a canonical URI")
    return entity, uid, path


def _require_catalog_target(conn, entity, uid, path):
    if not conn.execute(
        "SELECT 1 FROM artifact_versions WHERE entity_id=? AND version_uid=? AND closed=1",
        (entity, uid),
    ).fetchone() or (path is not None and not conn.execute(
        "SELECT 1 FROM artifact_files WHERE entity_id=? AND version_uid=? AND path=?",
        (entity, uid, path),
    ).fetchone()):
        raise ArtifactError("integrity_error", "Stored short link points to a missing target")


def validate_links(conn, store):
    for key, value in conn.execute("SELECT key, value FROM metadata WHERE key GLOB ?", (KEY_PREFIX + "*",)):
        token = key[len(KEY_PREFIX):]
        if (not is_token(PREFIX + token) or not isinstance(value, str)
                or not value.startswith("richi://artifact/")
                or not _fingerprint(value).startswith(token)):
            raise ArtifactError("integrity_error", "Stored short link metadata is invalid")
        entity, uid, path = _parse_stored_target(value, store)
        _require_catalog_target(conn, entity, uid, path)


def expand(conn, uri, *, project=None):
    if not is_short(uri):
        return uri
    token = uri[len(PREFIX):]
    if not is_token(uri):
        raise ArtifactError("invalid_reference", "Malformed artifact short link")
    target = _registered(conn, token)
    if target is None:
        message = "Artifact version not found" if project is not None else "Short link not found in this workspace"
        raise ArtifactError("not_found", message)
    store = metadata(conn, "artifact_store_uuid")
    entity, uid, path = _parse_stored_target(target, store)
    if project is not None and not conn.execute(
        "SELECT 1 FROM artifact_projects WHERE entity_id=? AND project_id=?", (entity, project)
    ).fetchone():
        raise ArtifactError("not_found", "Artifact version not found")
    _require_catalog_target(conn, entity, uid, path)
    return target


def shorten(conn, canonical_uri):
    """The command holds a write transaction across target lookup and registration."""
    digest = _fingerprint(canonical_uri)
    for length in TOKEN_LENGTHS:
        token = digest[:length]
        existing_uri = _registered(conn, token)
        if existing_uri is None:
            conn.execute("INSERT INTO metadata(key,value) VALUES (?,?)", (KEY_PREFIX + token, canonical_uri))
            return PREFIX + token
        if existing_uri == canonical_uri:
            return PREFIX + token
        if _fingerprint(existing_uri) == digest:
            break
    raise ArtifactError("short_link_conflict", "No unique short link for this artifact URI")


def existing(conn, canonical_uri):
    """Return an existing verified short link for canonical_uri without writing."""
    if not isinstance(canonical_uri, str) or not canonical_uri.startswith("richi://artifact/"):
        return None
    digest = _fingerprint(canonical_uri)
    for length in TOKEN_LENGTHS:
        token = digest[:length]
        stored = _registered(conn, token)
        if stored is None:
            return None
        if stored == canonical_uri:
            return PREFIX + token
        if _fingerprint(stored) == digest:
            break
    return None


def existing_many(conn, canonical_uris):
    """Resolve existing short links for many canonical URIs in batched SQL queries."""
    unique = []
    seen = set()
    for uri in canonical_uris:
        if isinstance(uri, str) and uri.startswith("richi://artifact/") and uri not in seen:
            seen.add(uri)
            unique.append(uri)
    if not unique:
        return {}
    result = {}
    first_len = TOKEN_LENGTHS[0]
    for start in range(0, len(unique), 400):
        chunk = unique[start:start + 400]
        by_first_key = {}
        for uri in chunk:
            digest = _fingerprint(uri)
            by_first_key.setdefault(KEY_PREFIX + digest[:first_len], []).append(uri)
        marks = ",".join("?" for _ in by_first_key)
        rows = {
            row[0]: row[1]
            for row in conn.execute(f"SELECT key, value FROM metadata WHERE key IN ({marks})", tuple(by_first_key))
        }
        for key, candidates in by_first_key.items():
            stored = rows.get(key)
            if stored is None:
                continue
            token = key[len(KEY_PREFIX):]
            if (not isinstance(stored, str) or not stored.startswith("richi://artifact/")
                    or not _fingerprint(stored).startswith(token)):
                raise ArtifactError("integrity_error", "Stored short link does not match its target")
            for uri in candidates:
                if stored == uri:
                    result[uri] = PREFIX + token
                else:
                    fallback = existing(conn, uri)
                    if fallback is not None:
                        result[uri] = fallback
    return result


def annotate_sources(conn, sources, project, schema):
    """Only an existing citation in this workspace can leave the selected project."""
    if not project or schema < 6:
        return
    citations = [source for source in sources if source["reference"].startswith(("richi://artifact/", PREFIX))]
    if not citations:
        return
    store = metadata(conn, "artifact_store_uuid")
    for source in citations:
        try:
            uri = expand(conn, source["reference"])
            entity, uid, path = objects.parse(uri, store)
        except ArtifactError:
            continue
        row = conn.execute(
            """SELECT EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=v.entity_id AND p.project_id=:project)
               FROM artifact_versions v LEFT JOIN artifact_files f
                 ON f.entity_id=v.entity_id AND f.version_uid=v.version_uid AND f.path=:path
               WHERE v.entity_id=:entity AND v.version_uid=:uid AND v.closed=1
                 AND (:path IS NULL OR f.path IS NOT NULL) AND (:sha IS NULL OR f.sha256=:sha)""",
            dict(project=project, entity=entity, uid=uid, path=path, sha=source.get("sha256")),
        ).fetchone()
        if row is not None:
            source["in_project"] = bool(row[0])
