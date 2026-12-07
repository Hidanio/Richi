"""Exact technical source anchors, artifact blob dirty queue, and span chunking.

Keeps verbatim technical references (`sources[]`, `source.git`, `richi://artifact/...`,
`ra:...`, published `artifact_files` paths, commit/blob digests, and code locators)
separate from stemmed natural-language tokens so exact file/URI/SHA lookups run in
O(log N) without polluting ordinary prose ranking.
"""

from datetime import datetime, timezone
import json
import re
from urllib.parse import unquote, urlsplit

from . import artifact_catalog, artifact_shortlinks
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
HEX64_FULL = re.compile(r"[0-9a-f]{64}")
HEX_QUERY = re.compile(r"(?:(git|sha256):)?([0-9a-fA-F]{7,64})", re.IGNORECASE)
SHORT_LINK_RE = re.compile(r"(?<![\w/:.-])ra:[A-Za-z0-9_-]{16,43}(?![A-Za-z0-9_-])(?![./][A-Za-z0-9_])")
RICHI_URI_RE = re.compile(r"richi://[^\s\"'<>()\[\]{},;`]+")
FILE_URI_RE = re.compile(r"file://[^\s\"'<>()\[\]{},;`]+")
HTTP_URI_RE = re.compile(r"https?://[^\s\"'<>()\[\]{},;`]+", re.IGNORECASE)
HTTP_PCT_URI_RE = re.compile(r"https?://[^\s\"'<>()\[\]{},;`]*%[0-9A-Fa-f]{2}[^\s\"'<>()\[\]{},;`]*", re.IGNORECASE)
RAW_TOKEN_RE = re.compile(r"(?:\./)?[^\s\"'<>()\[\]{},;]+")
SYMBOL_RE = re.compile(r"[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)+")
LINE_SUFFIX_RE = re.compile(r"^(.*?)(?::\d+(?::\d+)?)$")
NON_ISSUE_MASK_RE = re.compile(
    r"(?<![\w])(?:git|sha256):[0-9a-f]{7,64}(?![\w])"
    r"|(?<![\w-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![\w-])"
    r"|(?<![\w])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![\w])"
)
_UNRESERVED_ASCII = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PCT_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_PCT_TRIPLET_RE = re.compile(r"%[0-9a-fA-F]{2}")
_TRIM_URI_PUNCT = ".,;:!?\u2026"
_TRIM_TOKEN_PUNCT = ".,;:!?`'\"\u2026"
FRAGMENT_CHARS = 1500
FRAGMENT_STEP = 1200


def _objects_by_type(conn):
    grouped = {"table": set(), "trigger": set(), "index": set(), "view": set()}
    for name, kind in conn.execute("SELECT name, type FROM sqlite_master"):
        if kind in grouped:
            grouped[kind].add(name)
    return grouped


def _has_artifacts(conn):
    return conn is not None and artifact_catalog.has_artifacts(conn)


def _norm(value):
    return str(value or "").casefold().replace("ё", "е")


def _decode_pct_run(match):
    raw = bytes.fromhex(match.group(0).replace("%", ""))
    out = []
    idx = 0
    size = len(raw)
    while idx < size:
        b = raw[idx]
        if b < 0x80:
            out.append(chr(b) if b in _UNRESERVED_ASCII else "%{:02x}".format(b))
            idx += 1
            continue
        start = idx
        while idx < size and raw[idx] >= 0x80:
            idx += 1
        for ch in raw[start:idx].decode("utf-8", errors="surrogateescape"):
            code = ord(ch)
            if 0xDC80 <= code <= 0xDCFF:
                out.append("%{:02x}".format(code - 0xDC00))
            elif 0x80 <= code <= 0x9F or ch.isspace():
                out.extend("%{:02x}".format(x) for x in ch.encode("utf-8"))
            else:
                out.append(ch)
    return "".join(out)


def _decode_iri_preserving_reserved(part):
    if not part or "%" not in part:
        return part or ""
    return _PCT_RUN_RE.sub(_decode_pct_run, part)


def _http_url_parts(raw_url):
    parsed = urlsplit(raw_url)
    if not parsed.netloc:
        return None
    scheme_host = _norm(parsed.scheme + "://" + parsed.netloc)
    dec_path = _decode_iri_preserving_reserved(parsed.path or "")
    norm_path = _norm(dec_path).rstrip("/")
    norm_query = _norm(_decode_iri_preserving_reserved(parsed.query)) if parsed.query else ""
    return parsed, scheme_host, dec_path, norm_path, norm_query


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
    return ["richi_source_anchors_{}_{}".format(table, ev) for ev in ("INSERT".lower(), "UPDATE".lower(), "DELETE".lower())]


def owned_objects():
    names = {ANCHORS, ANCHORS_RECORD, ANCHOR_DIRTY, BLOB_DIRTY, BLOB_TRIGGER, VERSION_CLOSE_TRIGGER}
    for table in TABLES:
        names.update(_trigger_names(table))
    return names


def _split_path_locator(token):
    base, _, fragment = token.partition("#")
    line_match = LINE_SUFFIX_RE.fullmatch(base)
    if line_match:
        candidate = line_match.group(1)
        leaf_ext = _norm(candidate.rsplit("/", 1)[-1].rpartition(".")[2]) if "." in candidate else ""
        if "/" in candidate or leaf_ext in FILE_EXTENSIONS:
            base = candidate
    return base, fragment or None


def _add_path_keys(out, raw_path):
    cleaned = _norm(raw_path).strip()
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or len(cleaned) > MAX_VALUE_CHARS or (" " in cleaned and "/" not in cleaned):
        return
    out.add(cleaned)
    parts = [part for part in cleaned.split("/") if part and part not in {".", ".."}]
    for idx in range(len(parts)):
        suffix = "/".join(parts[idx:])
        if len(suffix) >= 3 and suffix not in SKIP_SEGMENTS:
            out.add(suffix)
    leaf = parts[-1] if parts else cleaned
    if "." in leaf:
        for sep in re.finditer(r"[-_:\s]", leaf):
            tail = leaf[sep.end():].strip()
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


def _add_reference_keys(out, reference, *, git_path=None):
    if not isinstance(reference, str) or not reference or len(reference) > MAX_VALUE_CHARS:
        return
    ref = reference.strip()
    if not ref or "\n" in ref or (" " in ref and not ref.startswith("/")):
        return
    norm_gpath = _norm(git_path).strip("/") if isinstance(git_path, str) and git_path.strip() else ""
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
    if lower.startswith("file://"):
        parsed = urlsplit(ref)
        raw_file_path = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw_file_path = "/" + parsed.netloc + raw_file_path
        clean_file_path, line_frag = _split_path_locator(raw_file_path)
        if clean_file_path:
            out.add(_norm("file://" + clean_file_path))
            if norm_gpath and clean_file_path.startswith("/") and _norm(clean_file_path).rstrip("/").endswith("/" + norm_gpath):
                out.add(_norm(clean_file_path.strip("/")))
            else:
                _add_path_keys(out, clean_file_path)
        if line_frag:
            _add_locator_keys(out, line_frag)
        if parsed.fragment:
            _add_locator_keys(out, unquote(parsed.fragment))
        return
    if lower.startswith(("http://", "https://")):
        parts = _http_url_parts(ref)
        if parts is not None:
            parsed, scheme_host, dec_path, norm_path, norm_query = parts
            if norm_path:
                base_url = scheme_host + norm_path
                out.add(base_url)
                if not norm_query:
                    out.add(base_url + "?")
                _add_path_keys(out, dec_path)
            if norm_query:
                out.add(scheme_host + norm_path + "?" + norm_query)
            if parsed.fragment:
                _add_locator_keys(out, unquote(parsed.fragment))
        return
    if lower.startswith("git:"):
        digest = lower[4:]
        if HEX_FULL.fullmatch(digest):
            out.add(digest)
            out.add("git:" + digest)
            return
    if lower.startswith("sha256:"):
        digest = lower[7:]
        if HEX64_FULL.fullmatch(digest):
            out.add(digest)
            out.add("sha256:" + digest)
            return
    out.add(lower)
    stripped_ref, frag = _split_path_locator(ref)
    if frag:
        _add_locator_keys(out, frag)
    if norm_gpath and stripped_ref.startswith("/") and _norm(stripped_ref).rstrip("/").endswith("/" + norm_gpath):
        cleaned_abs = _norm(stripped_ref.strip("/"))
        if cleaned_abs:
            out.add(cleaned_abs)
        return
    if ":" in stripped_ref and not lower.startswith(("entry:", "entity:", "edge:", "project:", "ra:")):
        _, _, rest = stripped_ref.partition(":")
        if rest and ("/" in rest or "." in rest):
            _add_path_keys(out, rest)
    if "/" in stripped_ref or "." in stripped_ref:
        _add_path_keys(out, stripped_ref)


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
    if project is None or not _has_artifacts(conn):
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


def _within_as_of(created_at, max_edge_dt):
    if max_edge_dt is None:
        return True
    if not isinstance(created_at, str):
        return False
    try:
        dt = datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc) <= max_edge_dt


def _is_catalog_artifact_entity(conn, entity_id):
    return (
        isinstance(entity_id, str)
        and entity_id.startswith("artifact:")
        and _has_artifacts(conn)
        and conn.execute("SELECT 1 FROM artifact_catalog WHERE entity_id=?", (entity_id,)).fetchone() is not None
    )


def _entity_has_closed_version_within(conn, entity_id, max_edge_dt):
    if max_edge_dt is None:
        return True
    return any(
        _within_as_of(created_at, max_edge_dt)
        for (created_at,) in conn.execute(
            "SELECT created_at FROM artifact_versions WHERE entity_id = ? AND closed = 1",
            (entity_id,),
        )
    )


def extract_record_anchors(conn, family, identity, raw_sources, *, project=None, max_edge_dt=None):
    """Extract all normalized exact anchor keys for one `entry`, `entity`, or `edge`."""
    if family == "entity" and isinstance(identity, str) and identity.startswith("artifact:"):
        if not _artifact_visible_in_project(conn, identity, project):
            return set()
        if max_edge_dt is not None and _is_catalog_artifact_entity(conn, identity) and not _entity_has_closed_version_within(conn, identity, max_edge_dt):
            return set()
    keys = set()
    for item in _decode_sources(raw_sources):
        if not isinstance(item, dict):
            continue
        git_info = item.get("git")
        gpath = git_info.get("path") if isinstance(git_info, dict) else None
        _add_reference_keys(keys, item.get("reference"), git_path=gpath)
        _add_locator_keys(keys, item.get("locator"))
        rev = item.get("revision")
        if isinstance(rev, str) and len(rev) <= 128:
            low_rev = _norm(rev).strip()
            if low_rev.startswith("sha256:"):
                digest = low_rev[7:]
                if HEX64_FULL.fullmatch(digest):
                    keys.add(digest)
                    keys.add("sha256:" + digest)
            else:
                if low_rev.startswith("git:"):
                    low_rev = low_rev[4:]
                if HEX_FULL.fullmatch(low_rev):
                    keys.add(low_rev)
                    keys.add("git:" + low_rev)
        sha = item.get("sha256")
        if isinstance(sha, str) and HEX_FULL.fullmatch(sha.lower()):
            low_sha = sha.lower()
            keys.add(low_sha)
            if len(low_sha) == 64:
                keys.add("sha256:" + low_sha)
        if isinstance(git_info, dict):
            if isinstance(gpath, str):
                _add_path_keys(keys, gpath)
                repo_id = git_info.get("repo_id")
                if isinstance(repo_id, str) and repo_id:
                    keys.add(_norm(repo_id + ":" + gpath))
            for field in ("commit", "blob"):
                digest = git_info.get(field)
                if isinstance(digest, str) and HEX_FULL.fullmatch(digest.lower()):
                    keys.add(digest.lower())
    if family == "entity" and isinstance(identity, str) and identity.startswith("artifact:") and _has_artifacts(conn):
        _add_artifact_entity_anchors(conn, identity, keys, project=project, max_edge_dt=max_edge_dt)
    return keys


def _add_artifact_entity_anchors(conn, entity_id, keys, *, project=None, max_edge_dt=None):
    """Index card URI and distinct published file paths without O(versions * files) duplication."""
    if not conn.execute("SELECT 1 FROM artifact_catalog WHERE entity_id=?", (entity_id,)).fetchone():
        return
    if not _artifact_visible_in_project(conn, entity_id, project):
        return
    if max_edge_dt is not None:
        allowed_uids = [
            uid
            for uid, created_at in conn.execute(
                "SELECT version_uid, created_at FROM artifact_versions WHERE entity_id=? AND closed=1",
                (entity_id,),
            )
            if _within_as_of(created_at, max_edge_dt)
        ]
        if not allowed_uids:
            return
    slug = entity_id.partition(":")[2]
    row = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
    store_uuid = row[0] if row else None
    if store_uuid and slug:
        keys.add(_norm("richi://artifact/{}/{}".format(store_uuid, slug)))
    if max_edge_dt is not None:
        marks = ",".join("?" for _ in allowed_uids)
        rows = conn.execute(
            "SELECT DISTINCT path FROM artifact_files WHERE entity_id=? AND version_uid IN (" + marks + ")",
            [entity_id, *allowed_uids],
        )
    else:
        rows = conn.execute(
            "SELECT DISTINCT f.path FROM artifact_files f "
            "JOIN artifact_versions v USING(entity_id, version_uid) WHERE f.entity_id=? AND v.closed=1",
            (entity_id,),
        )
    for (path,) in rows:
        _add_path_keys(keys, path)


def _expand_short_link_readonly(conn, token, *, project=None, max_edge_dt=None):
    if not _has_artifacts(conn) or not artifact_shortlinks.is_token(token):
        return None
    try:
        raw_expanded = artifact_shortlinks.expand(conn, token, project=project)
    except ArtifactError:
        return None
    expanded = _norm(raw_expanded)
    if max_edge_dt is not None and expanded.startswith("richi://artifact/"):
        parts = raw_expanded[len("richi://artifact/"):].split("/", 4)
        if len(parts) >= 4 and parts[2] == "versions":
            ver_row = conn.execute(
                "SELECT created_at FROM artifact_versions WHERE version_uid = ? AND closed = 1",
                (parts[3],),
            ).fetchone()
            if ver_row is None or not _within_as_of(ver_row[0], max_edge_dt):
                return None
        elif len(parts) >= 2:
            want_norm = _norm("artifact:" + parts[1])
            matches = [
                r[0]
                for r in conn.execute(
                    "SELECT entity_id FROM artifact_catalog WHERE entity_id = ? COLLATE NOCASE",
                    (want_norm,),
                )
                if _norm(r[0]) == want_norm
            ]
            if not matches or not any(_entity_has_closed_version_within(conn, eid, max_edge_dt) for eid in matches):
                return None
    return expanded


def opaque_uri_tokens(query):
    """Return ordered valid `ra:...` short links and trimmed opaque URIs in `query`."""
    if not query:
        return []
    tokens = []
    for match in SHORT_LINK_RE.finditer(query):
        short = match.group(0)
        if artifact_shortlinks.is_token(short):
            tokens.append(short)
    for pattern in (RICHI_URI_RE, FILE_URI_RE, HTTP_PCT_URI_RE):
        for uri in pattern.findall(query):
            trimmed = uri.rstrip(_TRIM_URI_PUNCT)
            if trimmed:
                tokens.append(trimmed)
    return tokens


def scrub_opaque_uris(query):
    """Replace valid `ra:...` short links and `richi://` / `file://` / percent-encoded HTTP URIs with spaces."""
    without_short = SHORT_LINK_RE.sub(
        lambda m: " " if artifact_shortlinks.is_token(m.group(0)) else m.group(0),
        query or "",
    )
    without_richi = RICHI_URI_RE.sub(" ", without_short)
    without_file = FILE_URI_RE.sub(" ", without_richi)
    return HTTP_PCT_URI_RE.sub(" ", without_file)


def mask_non_issue_identifiers(normalized_text):
    """Blank opaque URIs, UUIDs, `git:`/`sha256:` prefixes, and full digests with equal-length spaces."""
    if not normalized_text:
        return ""
    masked = SHORT_LINK_RE.sub(
        lambda m: (" " * (m.end() - m.start())) if artifact_shortlinks.is_token(m.group(0)) else m.group(0),
        normalized_text,
    )
    masked = RICHI_URI_RE.sub(lambda m: " " * (m.end() - m.start()), masked)
    masked = FILE_URI_RE.sub(lambda m: " " * (m.end() - m.start()), masked)
    masked = HTTP_URI_RE.sub(lambda m: _PCT_TRIPLET_RE.sub("   ", m.group(0)), masked)
    return NON_ISSUE_MASK_RE.sub(lambda m: " " * (m.end() - m.start()), masked)


def query_anchors(conn, query, *, project=None, max_edge_dt=None):
    """Return ordered `[{"label": str, "key": str, "hex_prefix": bool}, ...]` from `query`."""
    if not query or len(query) > 4096:
        return []
    found = []
    seen = set()

    def emit(label, key, hex_prefix=False):
        if not key or (label, key, hex_prefix) in seen:
            return
        seen.add((label, key, hex_prefix))
        found.append({"label": label, "key": key, "hex_prefix": hex_prefix})

    for match in SHORT_LINK_RE.finditer(query):
        short = match.group(0)
        if not artifact_shortlinks.is_token(short):
            continue
        expanded = _expand_short_link_readonly(conn, short, project=project, max_edge_dt=max_edge_dt)
        if expanded:
            emit(short, expanded)
            decoded = _norm(unquote(expanded))
            if decoded != expanded:
                emit(short, decoded)
        emit(short, _norm(short))

    for uri in RICHI_URI_RE.findall(query):
        trimmed = uri.rstrip(_TRIM_URI_PUNCT)
        low = _norm(trimmed)
        emit(trimmed, low)
        decoded = _norm(unquote(trimmed))
        if decoded != low:
            emit(trimmed, decoded)

    for file_uri in FILE_URI_RE.findall(query):
        trimmed = file_uri.rstrip(_TRIM_URI_PUNCT)
        parsed = urlsplit(trimmed)
        raw_file_path = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw_file_path = "/" + parsed.netloc + raw_file_path
        clean_file_path, _ = _split_path_locator(raw_file_path)
        cleaned_file = _norm(clean_file_path.strip("/"))
        if cleaned_file:
            emit(trimmed, cleaned_file)

    for http_uri in HTTP_URI_RE.findall(query):
        trimmed = http_uri.rstrip(_TRIM_URI_PUNCT)
        parts = _http_url_parts(trimmed)
        if parts is None:
            continue
        _, scheme_host, _, norm_path, norm_query = parts
        if norm_query:
            emit(trimmed, scheme_host + norm_path + "?" + norm_query)
            if norm_path:
                emit(trimmed, scheme_host + norm_path + "?")
        elif norm_path:
            emit(trimmed, scheme_host + norm_path)

    scrubbed = scrub_opaque_uris(query)
    for raw in RAW_TOKEN_RE.findall(scrubbed):
        tok = raw.strip(_TRIM_TOKEN_PUNCT)
        if len(tok) < 3:
            continue
        low_tok = _norm(tok)
        if low_tok.startswith(("entry:", "entity:", "edge:", "project:", "http://", "https://")):
            continue
        explicit_rel = tok.startswith(("./", "/"))
        check_tok = tok[2:] if tok.startswith("./") else tok
        hex_match = HEX_QUERY.fullmatch(check_tok)
        if hex_match:
            scheme = (hex_match.group(1) or "").lower()
            digits = hex_match.group(2)
            explicit_prefix = scheme in {"git", "sha256"}
            full_digest = len(digits) == 64 or (scheme != "sha256" and len(digits) == 40)
            mixed_short = any(ch.isdigit() for ch in digits) and any(ch in "abcdefABCDEF" for ch in digits)
            if explicit_prefix or full_digest or mixed_short:
                low_hex = digits.lower()
                emit(check_tok, low_hex, hex_prefix=len(low_hex) < 64)
                continue
        path_tok, _ = _split_path_locator(check_tok)
        if "/" in path_tok:
            segs = [seg for seg in path_tok.split("/") if seg and seg not in {".", ".."}]
            leaf_ext = _norm(segs[-1].rpartition(".")[2]) if segs and "." in segs[-1] else ""
            is_path = bool(
                segs
                and any(sum(ch.isalnum() for ch in seg) >= 2 for seg in segs)
                and (explicit_rel or len(segs) >= 3 or leaf_ext in FILE_EXTENSIONS)
            )
            if is_path:
                emit(tok, _norm(path_tok.strip("/")))
                continue
        if "." in path_tok:
            stem, _, ext = path_tok.rpartition(".")
            low_ext = _norm(ext)
            if stem and low_ext in FILE_EXTENSIONS and sum(ch.isalnum() for ch in stem) >= 1:
                emit(tok, _norm(path_tok))
                continue
        if ("." in check_tok or "::" in check_tok) and SYMBOL_RE.fullmatch(check_tok) and (
            "::" in check_tok or "_" in check_tok or any(ch.isupper() for ch in check_tok)
        ):
            emit(tok, _norm(check_tok))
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
    has_art = _has_artifacts(conn)
    if has_art:
        required[VERSION_CLOSE_TRIGGER] = "trigger"
        required[BLOB_DIRTY] = "table"
        required[BLOB_TRIGGER] = "trigger"
    dirty_has_reason = (
        ANCHOR_DIRTY in by_type["table"]
        and "reason" in {r[1] for r in conn.execute("PRAGMA table_info(" + ANCHOR_DIRTY + ")")}
    )
    blob_dirty_cols_ok = (
        not has_art
        or (
            BLOB_DIRTY in by_type["table"]
            and {"sha256", "reason"}.issubset({r[1] for r in conn.execute("PRAGMA table_info(" + BLOB_DIRTY + ")")})
        )
    )
    ready = (
        version == ANCHOR_VERSION
        and "entries" in families
        and dirty_has_reason
        and blob_dirty_cols_ok
        and all(name in by_type[kind] for name, kind in required.items())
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
        "fallback_records": {},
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
        info["fallback_records"][family] = conn.execute(
            "SELECT count(*) FROM " + ANCHOR_DIRTY + " WHERE family = ? AND reason = 'oversized'",
            (family,),
        ).fetchone()[0]
    if _has_artifacts(conn) and BLOB_DIRTY in by_type["table"]:
        info["artifact_blobs_dirty"] = conn.execute("SELECT count(*) FROM " + BLOB_DIRTY).fetchone()[0]
    return info


def _replace_anchors(conn, family, identity, raw_sources):
    conn.execute("DELETE FROM " + ANCHORS + " WHERE family = ? AND id = ?", (FAMILIES[family], identity))
    if raw_sources is not None:
        keys = extract_record_anchors(conn, family, identity, raw_sources)
        if len(keys) > MAX_ANCHORS_PER_RECORD:
            conn.execute(
                "INSERT OR REPLACE INTO " + ANCHOR_DIRTY + " (family, id, reason) VALUES (?, ?, 'oversized')",
                (family, identity),
            )
            return
        if keys:
            conn.executemany(
                "INSERT INTO " + ANCHORS + " (family, key, id) VALUES (?, ?, ?)",
                ((FAMILIES[family], key, identity) for key in sorted(keys)),
            )
    conn.execute("DELETE FROM " + ANCHOR_DIRTY + " WHERE family = ? AND id = ?", (family, identity))


def entity_dirty_state(conn, identity):
    if conn is None or not _schema_ready(conn)[3]:
        return None
    row = conn.execute(
        "SELECT reason FROM " + ANCHOR_DIRTY + " WHERE family = 'entity' AND id = ?",
        (identity,),
    ).fetchone()
    return row[0] if row is not None else None


def refresh_artifact_publication(conn, entity_id, manifest, *, prior_dirty=None):
    """Incrementally add newly published artifact path keys in O(F_new) without scanning old versions."""
    if conn is None or not _schema_ready(conn)[3]:
        return
    conn.execute("SAVEPOINT richi_source_anchor_pub")
    try:
        if prior_dirty == "oversized":
            conn.execute(
                "INSERT OR REPLACE INTO " + ANCHOR_DIRTY + " (family, id, reason) VALUES ('entity', ?, 'oversized')",
                (entity_id,),
            )
            conn.execute("RELEASE richi_source_anchor_pub")
            return
        if prior_dirty is None:
            new_keys = set()
            for item in manifest:
                _add_path_keys(new_keys, item[0])
            current_count = conn.execute(
                "SELECT count(*) FROM " + ANCHORS + " WHERE family = 2 AND id = ?",
                (entity_id,),
            ).fetchone()[0]
            if current_count + len(new_keys) <= MAX_ANCHORS_PER_RECORD:
                if new_keys:
                    conn.executemany(
                        "INSERT OR IGNORE INTO " + ANCHORS + " (family, key, id) VALUES (2, ?, ?)",
                        ((key, entity_id) for key in sorted(new_keys)),
                    )
                conn.execute("DELETE FROM " + ANCHOR_DIRTY + " WHERE family = 'entity' AND id = ?", (entity_id,))
                conn.execute("RELEASE richi_source_anchor_pub")
                return
        row = conn.execute("SELECT sources FROM entities WHERE id = ?", (entity_id,)).fetchone()
        _replace_anchors(conn, "entity", entity_id, row[0] if row is not None else None)
        conn.execute("RELEASE richi_source_anchor_pub")
    except BaseException:
        conn.execute("ROLLBACK TO richi_source_anchor_pub")
        conn.execute("RELEASE richi_source_anchor_pub")
        raise


def refresh_record(conn, table, identity, *, record=None):
    if table not in TABLES or not _schema_ready(conn)[3]:
        return
    family = TABLES[table]
    conn.execute("SAVEPOINT richi_source_anchor_refresh")
    try:
        dirty = conn.execute(
            "SELECT reason FROM " + ANCHOR_DIRTY + " WHERE family = ? AND id = ?",
            (family, identity),
        ).fetchone()
        if dirty is None or dirty[0] == "oversized":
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


def _dirty_upsert_sql(family, id_expr):
    return (
        "UPDATE " + ANCHOR_DIRTY + " SET reason = 'write' WHERE family = '" + family + "' AND id = " + id_expr + "; "
        "INSERT INTO " + ANCHOR_DIRTY + " (family, id, reason) SELECT '" + family + "', " + id_expr + ", 'write' "
        "WHERE NOT EXISTS (SELECT 1 FROM " + ANCHOR_DIRTY + " WHERE family = '" + family + "' AND id = " + id_expr + ");"
    )


def _install_table_triggers(conn, table, family):
    for ev, name in zip(("INSERT", "UPDATE", "DELETE"), _trigger_names(table)):
        refs = ["OLD", "NEW"] if ev == "UPDATE" else ["OLD" if ev == "DELETE" else "NEW"]
        stmts = " ".join(_dirty_upsert_sql(family, ref + ".id") for ref in refs)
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
    has_art = _has_artifacts(conn)
    had_blob_dirty = has_art and BLOB_DIRTY in by_type["table"]
    preserved_blobs = (
        {r[0] for r in conn.execute("SELECT sha256 FROM " + BLOB_DIRTY)} if had_blob_dirty else None
    )
    for table in TABLES:
        for name in _trigger_names(table):
            conn.execute("DROP TRIGGER IF EXISTS " + name)
    conn.execute("DROP TRIGGER IF EXISTS " + VERSION_CLOSE_TRIGGER)
    conn.execute("DROP TRIGGER IF EXISTS " + BLOB_TRIGGER)
    conn.execute("DROP INDEX IF EXISTS " + ANCHORS_RECORD)
    conn.execute("DROP TABLE IF EXISTS " + ANCHORS)
    conn.execute("DROP TABLE IF EXISTS " + ANCHOR_DIRTY)
    if has_art or version == ANCHOR_VERSION:
        conn.execute("DROP TABLE IF EXISTS " + BLOB_DIRTY)

    conn.execute(
        "CREATE TABLE " + ANCHORS + " (family INTEGER NOT NULL, key TEXT COLLATE BINARY NOT NULL, "
        "id TEXT NOT NULL, PRIMARY KEY (family, key, id)) WITHOUT ROWID"
    )
    conn.execute(
        "CREATE TABLE " + ANCHOR_DIRTY + " (family TEXT NOT NULL, id TEXT NOT NULL, "
        "reason TEXT NOT NULL DEFAULT 'write', PRIMARY KEY (family, id)) WITHOUT ROWID"
    )
    families = {table: family for table, family in TABLES.items() if table in by_type["table"]}
    for table, family in families.items():
        _install_table_triggers(conn, table, family)
        for rec_id, raw_sources in conn.execute("SELECT id, sources FROM " + table):
            _replace_anchors(conn, family, rec_id, raw_sources)
    conn.execute("CREATE INDEX " + ANCHORS_RECORD + " ON " + ANCHORS + " (family, id)")

    if has_art:
        _install_version_close_trigger(conn)
        _install_blob_dirty(conn, preserved_blobs)
    conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (ANCHOR_VERSION_KEY, ANCHOR_VERSION))


def _install_version_close_trigger(conn):
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS " + VERSION_CLOSE_TRIGGER + " AFTER UPDATE OF closed ON artifact_versions "
        "WHEN OLD.closed = 0 AND NEW.closed = 1 BEGIN "
        + _dirty_upsert_sql("entity", "NEW.entity_id")
        + " END"
    )


def _install_blob_dirty(conn, preserved_blobs=None):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS " + BLOB_DIRTY + " (sha256 TEXT PRIMARY KEY NOT NULL, "
        "reason TEXT NOT NULL DEFAULT 'write') WITHOUT ROWID"
    )
    if preserved_blobs is None:
        conn.execute(
            "INSERT OR IGNORE INTO " + BLOB_DIRTY + " (sha256, reason) SELECT sha256, 'write' FROM artifact_blobs"
        )
    elif preserved_blobs:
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
    if "reason" not in {r[1] for r in conn.execute("PRAGMA table_info(" + ANCHOR_DIRTY + ")")}:
        return
    if "entities" in by_type["table"]:
        missing_entity_triggers = any(name not in by_type["trigger"] for name in _trigger_names("entities"))
        if missing_entity_triggers:
            _install_table_triggers(conn, "entities", "entity")
            conn.execute(
                "INSERT OR IGNORE INTO " + ANCHOR_DIRTY + " (family, id, reason) SELECT 'entity', id, 'write' FROM entities"
            )
    if _has_artifacts(conn):
        _install_version_close_trigger(conn)
        preserved = {r[0] for r in conn.execute("SELECT sha256 FROM " + BLOB_DIRTY)} if BLOB_DIRTY in by_type["table"] else None
        _install_blob_dirty(conn, preserved)


def _upper_bound(prefix):
    for idx in range(len(prefix) - 1, -1, -1):
        if ord(prefix[idx]) < 0x10FFFF:
            return prefix[:idx] + chr(ord(prefix[idx]) + 1)
    return None


def _catalog_uri_entities(conn, key, *, entity_id=None, project=None, max_edge_dt=None):
    """Resolve `richi://artifact/...` URIs directly against canonical `artifact_*` tables."""
    if not _has_artifacts(conn) or not key.startswith("richi://artifact/"):
        return set()
    row = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
    store_uuid = _norm(row[0]) if row and row[0] else None
    if not store_uuid:
        return set()
    parts = key[len("richi://artifact/"):].split("/", 4)
    if len(parts) < 2 or parts[0] != store_uuid or not parts[1]:
        return set()
    slug_norm = parts[1]
    want_entity_norm = "artifact:" + slug_norm
    if len(parts) == 2:
        if entity_id is not None:
            if _norm(entity_id) != want_entity_norm or not _artifact_visible_in_project(conn, entity_id, project):
                return set()
            exists = conn.execute("SELECT 1 FROM artifact_catalog WHERE entity_id = ?", (entity_id,)).fetchone()
            return (
                {entity_id}
                if exists and _entity_has_closed_version_within(conn, entity_id, max_edge_dt)
                else set()
            )
        matches = {
            r[0]
            for r in conn.execute(
                "SELECT entity_id FROM artifact_catalog WHERE entity_id = ? COLLATE NOCASE",
                (want_entity_norm,),
            )
            if _norm(r[0]) == want_entity_norm
            and _artifact_visible_in_project(conn, r[0], project)
            and _entity_has_closed_version_within(conn, r[0], max_edge_dt)
        }
        return matches
    if len(parts) < 4 or parts[2] != "versions" or not parts[3]:
        return set()
    ver_uid = parts[3]
    ver_row = conn.execute(
        "SELECT entity_id, created_at FROM artifact_versions WHERE version_uid = ? AND closed = 1",
        (ver_uid,),
    ).fetchone()
    if ver_row is None or not _within_as_of(ver_row[1], max_edge_dt):
        return set()
    cand_id = ver_row[0]
    if entity_id is not None and cand_id != entity_id:
        return set()
    if _norm(cand_id) != want_entity_norm or not _artifact_visible_in_project(conn, cand_id, project):
        return set()
    if len(parts) == 4:
        return {cand_id}
    raw_rel = unquote(parts[4])
    want_path = _norm(raw_rel)
    exact_file = conn.execute(
        "SELECT 1 FROM artifact_files WHERE entity_id = ? AND version_uid = ? AND path = ?",
        (cand_id, ver_uid, raw_rel),
    ).fetchone()
    if exact_file is not None:
        return {cand_id}
    has_folded = any(
        _norm(r[0]) == want_path
        for r in conn.execute(
            "SELECT path FROM artifact_files WHERE entity_id = ? AND version_uid = ?",
            (cand_id, ver_uid),
        )
    )
    return {cand_id} if has_folded else set()


def _catalog_hex_entities(conn, key, hex_prefix, *, entity_id=None, project=None, max_edge_dt=None, sha256_only=False):
    """Resolve published file SHA-256 and version `commit_oid` values via `artifact_*` tables."""
    if not _has_artifacts(conn) or not re.fullmatch(r"[0-9a-f]{7,64}", key):
        return set()
    if entity_id is not None and not _artifact_visible_in_project(conn, entity_id, project):
        return set()
    found = set()
    upper = _upper_bound(key) if hex_prefix else None
    if hex_prefix and upper is not None:
        if entity_id is not None:
            if any(
                _within_as_of(cat, max_edge_dt)
                for (cat,) in conn.execute(
                    "SELECT v.created_at FROM artifact_files f JOIN artifact_versions v USING(entity_id, version_uid) "
                    "WHERE f.entity_id = ? AND v.closed = 1 AND f.sha256 >= ? AND f.sha256 < ?",
                    (entity_id, key, upper),
                )
            ):
                return {entity_id}
            if not sha256_only and len(key) <= 40 and any(
                _within_as_of(cat, max_edge_dt)
                for (cat,) in conn.execute(
                    "SELECT created_at FROM artifact_versions WHERE entity_id = ? AND closed = 1 "
                    "AND commit_oid IS NOT NULL AND lower(commit_oid) >= ? AND lower(commit_oid) < ?",
                    (entity_id, key, upper),
                )
            ):
                return {entity_id}
            return set()
        found.update(
            eid
            for eid, cat in conn.execute(
                "SELECT f.entity_id, v.created_at FROM artifact_files f "
                "JOIN artifact_versions v USING(entity_id, version_uid) "
                "WHERE f.sha256 >= ? AND f.sha256 < ? AND v.closed = 1",
                (key, upper),
            )
            if _within_as_of(cat, max_edge_dt) and _artifact_visible_in_project(conn, eid, project)
        )
        if not sha256_only and len(key) <= 40:
            found.update(
                eid
                for eid, cat in conn.execute(
                    "SELECT entity_id, created_at FROM artifact_versions "
                    "WHERE closed = 1 AND commit_oid IS NOT NULL AND lower(commit_oid) >= ? AND lower(commit_oid) < ?",
                    (key, upper),
                )
                if _within_as_of(cat, max_edge_dt) and _artifact_visible_in_project(conn, eid, project)
            )
        return found
    if len(key) == 64:
        if entity_id is not None:
            hit = any(
                _within_as_of(cat, max_edge_dt)
                for (cat,) in conn.execute(
                    "SELECT v.created_at FROM artifact_files f JOIN artifact_versions v USING(entity_id, version_uid) "
                    "WHERE f.sha256 = ? AND f.entity_id = ? AND v.closed = 1",
                    (key, entity_id),
                )
            )
            return {entity_id} if hit else set()
        found.update(
            eid
            for eid, cat in conn.execute(
                "SELECT f.entity_id, v.created_at FROM artifact_files f "
                "JOIN artifact_versions v USING(entity_id, version_uid) "
                "WHERE f.sha256 = ? AND v.closed = 1",
                (key,),
            )
            if _within_as_of(cat, max_edge_dt) and _artifact_visible_in_project(conn, eid, project)
        )
    elif not sha256_only and len(key) == 40:
        if entity_id is not None:
            hit = any(
                _within_as_of(cat, max_edge_dt)
                for (cat,) in conn.execute(
                    "SELECT created_at FROM artifact_versions WHERE entity_id = ? AND closed = 1 AND lower(commit_oid) = ?",
                    (entity_id, key),
                )
            )
            return {entity_id} if hit else set()
        found.update(
            eid
            for eid, cat in conn.execute(
                "SELECT entity_id, created_at FROM artifact_versions WHERE closed = 1 AND lower(commit_oid) = ?",
                (key,),
            )
            if _within_as_of(cat, max_edge_dt) and _artifact_visible_in_project(conn, eid, project)
        )
    return found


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
        sha256_only = item["label"].lower().startswith("sha256:")
        if item["hex_prefix"]:
            upper = _upper_bound(item["key"])
            clause = " AND key < ?" if upper is not None else ""
            if sha256_only:
                clause += " AND length(key) = 64"
            params = [fam, item["key"]] + ([upper] if upper is not None else [])
            result.update(
                row[0]
                for row in conn.execute(
                    "SELECT id FROM " + ANCHORS + " WHERE family = ? AND key >= ?" + clause,
                    params,
                )
            )
        if family == "entity" and _has_artifacts(conn):
            if item["key"].startswith("richi://artifact/"):
                result.update(_catalog_uri_entities(conn, item["key"]))
            elif item["hex_prefix"] or HEX_FULL.fullmatch(item["key"]):
                result.update(_catalog_hex_entities(conn, item["key"], item["hex_prefix"], sha256_only=sha256_only))
    result.update(row[0] for row in conn.execute("SELECT id FROM " + ANCHOR_DIRTY + " WHERE family = ?", (family,)))
    return result


def record_matches(conn, family, record, anchors, *, project=None, max_edge_dt=None):
    """Return deduplicated matched anchor labels for `record`."""
    if not anchors:
        return []
    identity = record["id"]
    keys = extract_record_anchors(
        conn, family, identity, record.get("sources", ()), project=project, max_edge_dt=max_edge_dt
    )
    is_catalog_artifact = family == "entity" and _is_catalog_artifact_entity(conn, identity)
    if not keys and not is_catalog_artifact:
        return []
    matched = []
    seen_labels = set()
    for item in anchors:
        if item["label"] in seen_labels:
            continue
        target = item["key"]
        sha256_only = item["label"].lower().startswith("sha256:")
        full_re = HEX64_FULL if sha256_only else HEX_FULL
        hit = (
            any(k.startswith(target) and full_re.fullmatch(k) for k in keys)
            if item["hex_prefix"]
            else ((not sha256_only or len(target) == 64) and target in keys)
        )
        if not hit and is_catalog_artifact:
            if target.startswith("richi://artifact/"):
                hit = bool(
                    _catalog_uri_entities(
                        conn, target, entity_id=identity, project=project, max_edge_dt=max_edge_dt
                    )
                )
            elif item["hex_prefix"] or full_re.fullmatch(target):
                hit = bool(
                    _catalog_hex_entities(
                        conn,
                        target,
                        item["hex_prefix"],
                        entity_id=identity,
                        project=project,
                        max_edge_dt=max_edge_dt,
                        sha256_only=sha256_only,
                    )
                )
        if hit:
            seen_labels.add(item["label"])
            matched.append(item["label"])
    return matched
