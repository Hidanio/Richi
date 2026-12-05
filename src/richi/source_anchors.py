"""Exact technical source anchors, artifact blob dirty queue, and span chunking.

Keeps verbatim technical references (`sources[]`, `source.git`, `richi://artifact/...`,
`ra:...`, published `artifact_files` paths, commit/blob digests, and code locators)
separate from stemmed natural-language tokens so exact file/URI/SHA lookups run in
O(log N) without polluting ordinary prose ranking.
"""

import json
import re
from urllib.parse import unquote, urlsplit

from . import artifact_shortlinks
from .errors import ArtifactError


ANCHOR_VERSION = "1"
ANCHOR_VERSION_KEY = "richi_source_anchor_version"
ANCHORS = "richi_source_anchors"
ANCHORS_RECORD = "richi_source_anchors_record"
ANCHOR_DIRTY = "richi_source_anchors_dirty"
BLOB_DIRTY = "richi_artifact_blob_dirty"
BLOB_TRIGGER = "richi_artifact_blob_dirty_insert"
VERSION_CLOSE_TRIGGER = "richi_source_anchors_artifact_close"
TABLES = {"entries": "entry", "entities": "entity"}
FAMILIES = {"entry": 1, "entity": 2}
MAX_VALUE_CHARS = 2048
MAX_ANCHORS_PER_RECORD = 4096

FILE_EXTENSIONS = frozenset({
    "py", "md", "sql", "json", "jsonl", "html", "css", "js", "cjs", "mjs", "ts", "tsx", "jsx",
    "rs", "go", "c", "h", "cc", "cpp", "hpp", "java", "kt", "swift", "rb", "php", "sh", "zsh",
    "bash", "toml", "yaml", "yml", "ini", "cfg", "txt", "csv", "tsv", "parquet", "png", "jpg",
    "jpeg", "webp", "svg", "pdf", "docx", "xlsx", "pptx", "whl", "tar", "gz", "bz2", "xz",
    "zip", "lock", "blob", "sqlite", "sqlite3", "db", "proto", "graphql", "xml",
})
SKIP_SEGMENTS = frozenset({
    "http", "https", "file", "git", "richi", "artifact", "versions", "users", "home", "work",
    "tmp", "var", "private", "com", "org", "net", "io", "dev", "test", "local", "localhost",
})
HEX_FULL = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
HEX_QUERY = re.compile(r"(?:git:)?([0-9a-fA-F]{7,64})")
SHORT_LINK_RE = re.compile(r"(?<![\w/:.-])ra:[A-Za-z0-9_-]{16,43}(?![A-Za-z0-9_-])(?![./][A-Za-z0-9_])")
RICHI_URI_RE = re.compile(r"richi://[^\s\"'<>()\[\]{},;]+")
RAW_TOKEN_RE = re.compile(r"(?:\./)?[^\s\"'<>()\[\]{},;]+")
SYMBOL_RE = re.compile(r"[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)+")
FRAGMENT_CHARS = 1500
FRAGMENT_STEP = 1200


def _objects_by_type(conn):
    grouped = {"table": set(), "trigger": set(), "index": set(), "view": set()}
    for name, kind in conn.execute("SELECT name, type FROM sqlite_master"):
        if kind in grouped:
            grouped[kind].add(name)
    return grouped


def _norm(value):
    return str(value or "").casefold().replace("ё", "е")


def chunk_text(text, max_chars=FRAGMENT_CHARS, step=FRAGMENT_STEP):
    """Return `(start_char, end_char, body)` windows covering `text`."""
    length = len(text)
    if length == 0:
        return [(0, 0, "")]
    stop = max(1, length - max_chars + step)
    windows = []
    for start in range(0, stop, step):
        end = min(length, start + max_chars)
        windows.append((start, end, text[start:end]))
    return windows


def _trigger_names(table):
    return ["richi_source_anchors_{}_{}".format(table, ev) for ev in ("insert", "update", "delete")]


def owned_objects():
    names = {ANCHORS, ANCHORS_RECORD, ANCHOR_DIRTY, BLOB_DIRTY, BLOB_TRIGGER, VERSION_CLOSE_TRIGGER}
    for table in TABLES:
        names.update(_trigger_names(table))
    return names


def _add_path_keys(out, raw_path):
    cleaned = _norm(raw_path).strip()
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or len(cleaned) > MAX_VALUE_CHARS or " " in cleaned and "/" not in cleaned:
        return
    out.add(cleaned)
    parts = [part for part in cleaned.split("/") if part and part not in {".", ".."}]
    for idx in range(len(parts)):
        suffix = "/".join(parts[idx:])
        if len(suffix) >= 3 and suffix not in SKIP_SEGMENTS:
            out.add(suffix)
    leaf = parts[-1] if parts else cleaned
    if "." in leaf:
        for sep in re.finditer(r"[-_:]", leaf):
            tail = leaf[sep.end():]
            if "." in tail and len(tail) >= 4:
                out.add(tail)


def _add_locator_keys(out, locator):
    if not isinstance(locator, str) or not locator or len(locator) > MAX_VALUE_CHARS:
        return
    for sym in SYMBOL_RE.findall(locator):
        lowered = _norm(sym)
        if len(lowered) >= 3:
            out.add(lowered)
            for sep in re.finditer(r"(?:\.|::)", lowered):
                tail = lowered[sep.end():]
                if len(tail) >= 3 and tail not in SKIP_SEGMENTS:
                    out.add(tail)
    for token in re.findall(r"#?[\w.-]{3,128}", locator):
        cleaned = _norm(token.lstrip("#"))
        if len(cleaned) >= 3 and cleaned not in SKIP_SEGMENTS:
            out.add(cleaned)


def _add_reference_keys(out, reference):
    if not isinstance(reference, str) or not reference or len(reference) > MAX_VALUE_CHARS:
        return
    ref = reference.strip()
    if not ref or "\n" in ref or " " in ref:
        return
    lower = _norm(ref)
    if lower.startswith("richi://artifact/"):
        out.add(lower)
        decoded = _norm(unquote(ref))
        out.add(decoded)
        parts = ref[len("richi://artifact/"):].split("/", 4)
        if len(parts) >= 2:
            out.add(_norm("richi://artifact/" + parts[0] + "/" + parts[1]))
        if len(parts) >= 4 and parts[2] == "versions":
            out.add(_norm("richi://artifact/" + "/".join(parts[:4])))
        if len(parts) == 5 and parts[2] == "versions":
            _add_path_keys(out, unquote(parts[4]))
            _add_path_keys(out, parts[4])
        return
    if lower.startswith(("http://", "https://")):
        parsed = urlsplit(ref)
        base = _norm(parsed.scheme + "://" + parsed.netloc + parsed.path.rstrip("/"))
        if base:
            out.add(base)
        if parsed.path and parsed.path != "/":
            _add_path_keys(out, unquote(parsed.path))
        if parsed.fragment:
            _add_locator_keys(out, parsed.fragment)
        return
    if lower.startswith("git:"):
        digest = lower[4:]
        if HEX_FULL.fullmatch(digest):
            out.add(digest)
            out.add("git:" + digest)
            return
    out.add(lower)
    if ":" in ref and not lower.startswith(("entry:", "entity:", "edge:", "project:", "ra:")):
        prefix, _, rest = ref.partition(":")
        if rest and ("/" in rest or "." in rest):
            _add_path_keys(out, rest)
    if "/" in ref or "." in ref:
        _add_path_keys(out, ref)


def _decode_sources(raw_sources):
    if isinstance(raw_sources, list):
        return raw_sources
    if not isinstance(raw_sources, str) or not raw_sources or raw_sources == "[]":
        return ()
    try:
        parsed = json.loads(raw_sources)
    except ValueError:
        return ()
    return parsed if isinstance(parsed, list) else ()


def _artifact_visible_in_project(conn, entity_id, project):
    if project is None or conn is None:
        return True
    tables = _objects_by_type(conn)["table"]
    if "artifact_catalog" not in tables or "artifact_projects" not in tables:
        return True
    if not conn.execute("SELECT 1 FROM artifact_catalog WHERE entity_id=?", (entity_id,)).fetchone():
        return True
    return (
        conn.execute(
            "SELECT 1 FROM artifact_projects WHERE entity_id=? AND project_id=?",
            (entity_id, project),
        ).fetchone()
        is not None
    )


def extract_record_anchors(conn, family, identity, raw_sources, *, project=None):
    """Extract normalized exact anchor keys for one `entry` or `entity`."""
    if family == "entity" and isinstance(identity, str) and identity.startswith("artifact:"):
        if not _artifact_visible_in_project(conn, identity, project):
            return set()
    keys = set()
    for item in _decode_sources(raw_sources):
        if not isinstance(item, dict):
            continue
        _add_reference_keys(keys, item.get("reference"))
        _add_locator_keys(keys, item.get("locator"))
        rev = item.get("revision")
        if isinstance(rev, str) and len(rev) <= 128:
            low_rev = _norm(rev).strip()
            if low_rev.startswith("git:"):
                low_rev = low_rev[4:]
            if HEX_FULL.fullmatch(low_rev):
                keys.add(low_rev)
                keys.add("git:" + low_rev)
        sha = item.get("sha256")
        if isinstance(sha, str) and HEX_FULL.fullmatch(sha.lower()):
            keys.add(sha.lower())
        git_info = item.get("git")
        if isinstance(git_info, dict):
            gpath = git_info.get("path")
            if isinstance(gpath, str):
                _add_path_keys(keys, gpath)
                repo_id = git_info.get("repo_id")
                if isinstance(repo_id, str) and repo_id:
                    keys.add(_norm(repo_id + ":" + gpath))
            for field in ("commit", "blob"):
                digest = git_info.get(field)
                if isinstance(digest, str) and HEX_FULL.fullmatch(digest.lower()):
                    keys.add(digest.lower())
    if family == "entity" and isinstance(identity, str) and identity.startswith("artifact:") and conn is not None:
        _add_artifact_entity_anchors(conn, identity, keys, project=project)
    if len(keys) > MAX_ANCHORS_PER_RECORD:
        ordered = sorted(keys, key=lambda key: (bool(HEX_FULL.fullmatch(key)), key))
        return set(ordered[:MAX_ANCHORS_PER_RECORD])
    return keys


def _add_artifact_entity_anchors(conn, entity_id, keys, *, project=None):
    from . import artifact_objects

    tables = _objects_by_type(conn)["table"]
    if not {"artifact_versions", "artifact_files", "metadata"}.issubset(tables):
        return
    if not _artifact_visible_in_project(conn, entity_id, project):
        return
    slug = entity_id.partition(":")[2]
    row = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
    store_uuid = row[0] if row else None
    if store_uuid and slug:
        card_uri = "richi://artifact/{}/{}".format(store_uuid, slug)
        keys.add(_norm(card_uri))
    for ver_uid, commit_oid in conn.execute(
        "SELECT version_uid, commit_oid FROM artifact_versions WHERE entity_id=? AND closed=1",
        (entity_id,),
    ):
        if store_uuid and slug:
            ver_uri = "richi://artifact/{}/{}/versions/{}".format(store_uuid, slug, ver_uid)
            keys.add(_norm(ver_uri))
        if isinstance(commit_oid, str) and HEX_FULL.fullmatch(commit_oid.lower()):
            keys.add(commit_oid.lower())
    for ver_uid, path, sha in conn.execute(
        "SELECT f.version_uid, f.path, f.sha256 FROM artifact_files f "
        "JOIN artifact_versions v USING(entity_id, version_uid) WHERE f.entity_id=? AND v.closed=1",
        (entity_id,),
    ):
        _add_path_keys(keys, path)
        if store_uuid and slug:
            file_uri = artifact_objects.address(store_uuid, entity_id, ver_uid, path)
            keys.add(_norm(file_uri))
            keys.add(_norm(unquote(file_uri)))
        if isinstance(sha, str) and HEX_FULL.fullmatch(sha.lower()):
            keys.add(sha.lower())


def _expand_short_link_readonly(conn, token, *, project=None):
    if conn is None or not artifact_shortlinks.is_token(token):
        return None
    tables = _objects_by_type(conn)["table"]
    needed = {"metadata", "artifact_versions", "artifact_files"}
    if project is not None:
        needed.add("artifact_projects")
    if not needed.issubset(tables):
        return None
    try:
        return _norm(artifact_shortlinks.expand(conn, token, project=project))
    except ArtifactError:
        return None


def scrub_opaque_uris(query):
    """Replace valid `ra:...` short links and `richi://...` URIs with spaces."""
    without_short = SHORT_LINK_RE.sub(
        lambda m: " " if artifact_shortlinks.is_token(m.group(0)) else m.group(0),
        query or "",
    )
    return RICHI_URI_RE.sub(" ", without_short)


def query_anchors(conn, query, *, project=None):
    """Return ordered `[{"label": str, "key": str, "hex_prefix": bool}, ...]` from `query`."""
    if not query or len(query) > 4096:
        return []
    found = []
    seen = set()

    def emit(label, key, hex_prefix=False):
        if not key or (key, hex_prefix) in seen:
            return
        seen.add((key, hex_prefix))
        found.append({"label": label, "key": key, "hex_prefix": hex_prefix})

    for match in SHORT_LINK_RE.finditer(query):
        short = match.group(0)
        if not artifact_shortlinks.is_token(short):
            continue
        expanded = _expand_short_link_readonly(conn, short, project=project)
        if expanded:
            emit(short, expanded)
            decoded = _norm(unquote(expanded))
            if decoded != expanded:
                emit(short, decoded)
        emit(short, _norm(short))

    for uri in RICHI_URI_RE.findall(query):
        trimmed = uri.rstrip(".,;:!?")
        low = _norm(trimmed)
        emit(trimmed, low)
        decoded = _norm(unquote(trimmed))
        if decoded != low:
            emit(trimmed, decoded)

    scrubbed = scrub_opaque_uris(query)
    for raw in RAW_TOKEN_RE.findall(scrubbed):
        tok = raw.strip(".,;:!?`'\"")
        if len(tok) < 3 or tok.startswith(("http://", "https://", "entry:", "entity:", "edge:", "project:")):
            continue
        explicit_rel = raw.strip(".,;:!?`'\"").startswith(("./", "/"))
        if tok.startswith("./"):
            tok = tok[2:]
        hex_match = HEX_QUERY.fullmatch(tok)
        if hex_match:
            digits = hex_match.group(1)
            explicit_git = tok.lower().startswith("git:")
            full_digest = len(digits) in {40, 64}
            mixed_short = any(ch.isdigit() for ch in digits) and any(ch in "abcdefABCDEF" for ch in digits)
            if explicit_git or full_digest or mixed_short:
                low_hex = digits.lower()
                emit(tok, low_hex, hex_prefix=len(low_hex) < 64)
                continue
        if "/" in tok:
            segs = [seg for seg in tok.split("/") if seg and seg not in {".", ".."}]
            leaf_ext = _norm(segs[-1].rpartition(".")[2]) if segs and "." in segs[-1] else ""
            is_path = bool(
                segs
                and any(sum(ch.isalnum() for ch in seg) >= 2 for seg in segs)
                and (explicit_rel or len(segs) >= 3 or leaf_ext in FILE_EXTENSIONS)
            )
            if is_path:
                emit(tok, _norm(tok.strip("/")))
                continue
        if "." in tok:
            stem, _, ext = tok.rpartition(".")
            low_ext = _norm(ext)
            if stem and low_ext in FILE_EXTENSIONS and sum(ch.isalnum() for ch in stem) >= 1:
                emit(tok, _norm(tok))
                continue
        if ("." in tok or "::" in tok) and SYMBOL_RE.fullmatch(tok) and any(ch.isupper() for ch in tok):
            emit(tok, _norm(tok))
    return found


def _schema_ready(conn):
    by_type = _objects_by_type(conn)
    if "metadata" not in by_type["table"]:
        return by_type, {}, None, False
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ANCHOR_VERSION_KEY,)).fetchone()
    version = row[0] if row else None
    families = {table: family for table, family in TABLES.items() if table in by_type["table"]}
    required = {ANCHORS: "table", ANCHOR_DIRTY: "table", ANCHORS_RECORD: "index"}
    for table in families:
        required.update({name: "trigger" for name in _trigger_names(table)})
    if "artifact_versions" in by_type["table"]:
        required[VERSION_CLOSE_TRIGGER] = "trigger"
    if "artifact_blobs" in by_type["table"]:
        required[BLOB_DIRTY] = "table"
        required[BLOB_TRIGGER] = "trigger"
    ready = version == ANCHOR_VERSION and "entries" in families and all(
        name in by_type[kind] for name, kind in required.items()
    )
    return by_type, families, version, ready


def status(conn):
    by_type, families, version, ready = _schema_ready(conn)
    info = {
        "available": ready,
        "version": version,
        "supported_version": ANCHOR_VERSION,
        "keys": {},
        "dirty": {},
        "artifact_blobs_dirty": 0,
    }
    if not ready:
        info["status"] = "absent" if version is None else "unsupported" if version != ANCHOR_VERSION else "incomplete"
        return info
    info["status"] = "ready"
    for family in families.values():
        info["keys"][family] = conn.execute(
            "SELECT count(*) FROM " + ANCHORS + " WHERE family = ?", (FAMILIES[family],)
        ).fetchone()[0]
        info["dirty"][family] = conn.execute(
            "SELECT count(*) FROM " + ANCHOR_DIRTY + " WHERE family = ?", (family,)
        ).fetchone()[0]
    if BLOB_DIRTY in by_type["table"]:
        info["artifact_blobs_dirty"] = conn.execute("SELECT count(*) FROM " + BLOB_DIRTY).fetchone()[0]
    return info


def _replace_anchors(conn, family, identity, raw_sources):
    conn.execute("DELETE FROM " + ANCHORS + " WHERE family = ? AND id = ?", (FAMILIES[family], identity))
    if raw_sources is not None:
        keys = extract_record_anchors(conn, family, identity, raw_sources)
        if keys:
            conn.executemany(
                "INSERT INTO " + ANCHORS + " (family, key, id) VALUES (?, ?, ?)",
                ((FAMILIES[family], key, identity) for key in sorted(keys)),
            )
    conn.execute("DELETE FROM " + ANCHOR_DIRTY + " WHERE family = ? AND id = ?", (family, identity))


def refresh_record(conn, table, identity, *, record=None):
    if table not in TABLES or not _schema_ready(conn)[3]:
        return
    family = TABLES[table]
    conn.execute("SAVEPOINT richi_source_anchor_refresh")
    try:
        dirty = conn.execute(
            "SELECT 1 FROM " + ANCHOR_DIRTY + " WHERE family = ? AND id = ?",
            (family, identity),
        ).fetchone()
        if dirty is None:
            conn.execute("RELEASE richi_source_anchor_refresh")
            return
        if record is not None and "sources" in record:
            raw_sources = record["sources"]
        else:
            row = conn.execute("SELECT sources FROM " + table + " WHERE id = ?", (identity,)).fetchone()
            raw_sources = row[0] if row is not None else None
        _replace_anchors(conn, family, identity, raw_sources)
        conn.execute("RELEASE richi_source_anchor_refresh")
    except BaseException:
        conn.execute("ROLLBACK TO richi_source_anchor_refresh")
        conn.execute("RELEASE richi_source_anchor_refresh")
        raise


def _install_table_triggers(conn, table, family):
    for ev, name in zip(("INSERT", "UPDATE", "DELETE"), _trigger_names(table)):
        refs = ["OLD", "NEW"] if ev == "UPDATE" else ["OLD" if ev == "DELETE" else "NEW"]
        stmts = " ".join(
            "INSERT INTO " + ANCHOR_DIRTY + " (family, id) SELECT '" + family + "', " + ref + ".id "
            "WHERE NOT EXISTS (SELECT 1 FROM " + ANCHOR_DIRTY + " WHERE family = '" + family
            + "' AND id = " + ref + ".id);"
            for ref in refs
        )
        cond = " WHEN OLD.id IS NOT NEW.id OR OLD.sources IS NOT NEW.sources" if ev == "UPDATE" else ""
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS " + name + " AFTER " + ev + " ON " + table + cond + " BEGIN " + stmts + " END"
        )


def build(conn, objects, api):
    by_type = _objects_by_type(conn)
    all_names = set().union(*by_type.values())
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ANCHOR_VERSION_KEY,)).fetchone()
    version = row[0] if row else None
    owned = owned_objects()
    if version is None and owned.intersection(all_names):
        raise api.MemoryError("Reserved source anchor index objects exist without an ownership marker")
    if version not in {None, ANCHOR_VERSION}:
        raise api.MemoryError("Unsupported derived source anchor index version")
    preserved_blobs = set()
    if BLOB_DIRTY in by_type["table"]:
        preserved_blobs = {r[0] for r in conn.execute("SELECT sha256 FROM " + BLOB_DIRTY)}
    for table in TABLES:
        for name in _trigger_names(table):
            conn.execute("DROP TRIGGER IF EXISTS " + name)
    conn.execute("DROP TRIGGER IF EXISTS " + VERSION_CLOSE_TRIGGER)
    conn.execute("DROP TRIGGER IF EXISTS " + BLOB_TRIGGER)
    conn.execute("DROP INDEX IF EXISTS " + ANCHORS_RECORD)
    conn.execute("DROP TABLE IF EXISTS " + ANCHORS)
    conn.execute("DROP TABLE IF EXISTS " + ANCHOR_DIRTY)
    conn.execute("DROP TABLE IF EXISTS " + BLOB_DIRTY)

    conn.execute(
        "CREATE TABLE " + ANCHORS + " (family INTEGER NOT NULL, key TEXT COLLATE BINARY NOT NULL, "
        "id TEXT NOT NULL, PRIMARY KEY (family, key, id)) WITHOUT ROWID"
    )
    conn.execute(
        "CREATE TABLE " + ANCHOR_DIRTY + " (family TEXT NOT NULL, id TEXT NOT NULL, "
        "PRIMARY KEY (family, id)) WITHOUT ROWID"
    )
    families = {table: family for table, family in TABLES.items() if table in by_type["table"]}
    for table, family in families.items():
        _install_table_triggers(conn, table, family)
        for rec_id, raw_sources in conn.execute("SELECT id, sources FROM " + table):
            _replace_anchors(conn, family, rec_id, raw_sources)
    conn.execute("CREATE INDEX " + ANCHORS_RECORD + " ON " + ANCHORS + " (family, id)")

    if "artifact_versions" in by_type["table"]:
        _install_version_close_trigger(conn)
    if "artifact_blobs" in by_type["table"]:
        _install_blob_dirty(conn, preserved_blobs)
    conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (ANCHOR_VERSION_KEY, ANCHOR_VERSION))


def _install_version_close_trigger(conn):
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS " + VERSION_CLOSE_TRIGGER + " AFTER UPDATE OF closed ON artifact_versions "
        "WHEN OLD.closed = 0 AND NEW.closed = 1 BEGIN "
        "INSERT INTO " + ANCHOR_DIRTY + " (family, id) SELECT 'entity', NEW.entity_id "
        "WHERE NOT EXISTS (SELECT 1 FROM " + ANCHOR_DIRTY + " WHERE family = 'entity' AND id = NEW.entity_id); END"
    )


def _install_blob_dirty(conn, preserved_blobs=()):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS " + BLOB_DIRTY + " (sha256 TEXT PRIMARY KEY NOT NULL, "
        "reason TEXT NOT NULL DEFAULT 'write') WITHOUT ROWID"
    )
    if preserved_blobs:
        existing = {r[0] for r in conn.execute("SELECT sha256 FROM artifact_blobs")} & set(preserved_blobs)
        conn.executemany(
            "INSERT OR IGNORE INTO " + BLOB_DIRTY + " (sha256, reason) VALUES (?, 'write')",
            [(sha,) for sha in sorted(existing)],
        )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS " + BLOB_TRIGGER + " AFTER INSERT ON artifact_blobs BEGIN "
        "INSERT INTO " + BLOB_DIRTY + " (sha256, reason) SELECT NEW.sha256, 'write' "
        "WHERE NOT EXISTS (SELECT 1 FROM " + BLOB_DIRTY + " WHERE sha256 = NEW.sha256); END"
    )


def install_artifact_hooks(conn):
    """Attach entity/artifact triggers to an already-built anchor index during schema migration."""
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ANCHOR_VERSION_KEY,)).fetchone()
    if not row or row[0] != ANCHOR_VERSION:
        return
    by_type = _objects_by_type(conn)
    if ANCHOR_DIRTY not in by_type["table"]:
        return
    if "entities" in by_type["table"]:
        missing_entity_triggers = any(name not in by_type["trigger"] for name in _trigger_names("entities"))
        if missing_entity_triggers:
            _install_table_triggers(conn, "entities", "entity")
            conn.execute(
                "INSERT OR IGNORE INTO " + ANCHOR_DIRTY + " (family, id) SELECT 'entity', id FROM entities"
            )
    if "artifact_versions" in by_type["table"]:
        _install_version_close_trigger(conn)
    if "artifact_blobs" in by_type["table"]:
        _install_blob_dirty(conn)


def _upper_bound(prefix):
    for idx in range(len(prefix) - 1, -1, -1):
        if ord(prefix[idx]) < 0x10FFFF:
            return prefix[:idx] + chr(ord(prefix[idx]) + 1)
    return None


def lookup_ids(conn, family, anchors):
    """Return candidate IDs matching `anchors` via `richi_source_anchors`, or `None` if unindexed."""
    if not anchors:
        return set()
    if conn is None or not _schema_ready(conn)[3]:
        return None
    fam = FAMILIES[family]
    exact = sorted({item["key"] for item in anchors if not item["hex_prefix"]})
    result = set()
    for start in range(0, len(exact), 400):
        batch = exact[start:start + 400]
        result.update(
            row[0]
            for row in conn.execute(
                "SELECT id FROM " + ANCHORS + " WHERE family = ? AND key IN (" + ",".join("?" for _ in batch) + ")",
                [fam, *batch],
            )
        )
    for item in anchors:
        if item["hex_prefix"]:
            upper = _upper_bound(item["key"])
            clause = " AND key < ?" if upper is not None else ""
            params = [fam, item["key"]] + ([upper] if upper is not None else [])
            result.update(
                row[0]
                for row in conn.execute(
                    "SELECT id FROM " + ANCHORS + " WHERE family = ? AND key >= ?" + clause,
                    params,
                )
            )
    result.update(row[0] for row in conn.execute("SELECT id FROM " + ANCHOR_DIRTY + " WHERE family = ?", (family,)))
    return result


def record_matches(conn, family, record, anchors, *, project=None):
    """Return deduplicated matched anchor labels for `record`."""
    if not anchors:
        return []
    keys = extract_record_anchors(conn, family, record["id"], record.get("sources", ()), project=project)
    if not keys:
        return []
    matched = []
    seen_labels = set()
    for item in anchors:
        target = item["key"]
        hit = (
            any(k.startswith(target) and HEX_FULL.fullmatch(k) for k in keys)
            if item["hex_prefix"]
            else target in keys
        )
        if hit and item["label"] not in seen_labels:
            seen_labels.add(item["label"])
            matched.append(item["label"])
    return matched
