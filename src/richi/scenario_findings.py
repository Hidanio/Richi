"""Grounded review checks (no_dirty_git, findings_grounded) and read-side finding dedup/consensus.

All I/O helpers here are strictly read-only, bounded by file size, total bytes, item count and wall-clock
deadline, and designed to run completely outside SQLite write transactions.
"""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import unicodedata

from . import compact, git_evidence, scenario_format


SEVERITIES = ("P0", "P1", "P2", "nit")
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "nit": 3}
MAX_GROUNDED_FINDINGS = 100
MAX_TITLE_CHARS = 300
MIN_TITLE_CHARS = 3
MIN_EVIDENCE_CHARS = 10
MAX_EVIDENCE_CHARS = 4000
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_IO_SECONDS = 5.0
MAX_FINGERPRINT_FILES = 200
CLUSTER_LINE_DIAMETER = 12
_CHUNK_BYTES = 64 * 1024

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_CAMEL_SPLIT = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_]{2,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "into", "not", "are", "was", "were",
    "has", "have", "can", "may", "will", "should", "must", "use", "used", "line", "file", "code",
    "check", "return", "true", "false", "none", "null", "def", "class", "function", "const", "let",
    "var", "import", "else", "elif", "try", "except", "catch", "self", "what", "where", "which",
    "или", "для", "при", "как", "что", "это", "все", "без", "под", "над", "если", "нет", "так",
})


def _safe_rel_repo_path(rel_path):
    """Validate a relative POSIX file path inside the repo, rejecting traversal and .git paths."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None, "file must be nonempty relative POSIX text"
    clean = rel_path.strip()
    if len(clean) > 500 or "\x00" in clean:
        return None, "invalid file path length or NUL byte"
    if clean.startswith("/") or "\\" in clean or re.match(r"^[A-Za-z]:", clean):
        return None, "file must be a relative POSIX path: " + clean[:80]
    parts = clean.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None, "file must not contain empty, '.' or '..' segments: " + clean[:80]
    if any(seg.casefold() == ".git" for seg in parts):
        return None, "file must not target .git internals: " + clean[:80]
    return clean, None


def _open_regular_inside_root(root, rel_path):
    """Safely open a regular file inside root using anchored component-wise dir_fd + O_NOFOLLOW + O_NONBLOCK."""
    resolved_root = Path(root).resolve()
    parts = rel_path.split("/")
    if not parts or any(seg in ("", ".", "..") or seg.casefold() == ".git" for seg in parts):
        return None, "invalid path: " + rel_path
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    cur_fd = None
    try:
        cur_fd = os.open(str(resolved_root), dir_flags)
        for seg in parts[:-1]:
            nxt_fd = os.open(seg, dir_flags | nofollow, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt_fd
        fd = os.open(parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=cur_fd)
    except OSError:
        # Distinguish symlink escape vs missing file for clear diagnostics
        try:
            (resolved_root / rel_path).resolve().relative_to(resolved_root)
        except (OSError, ValueError):
            return None, "path escapes project root: " + rel_path
        return None, "file not found or unreadable regular file: " + rel_path
    finally:
        if cur_fd is not None:
            try:
                os.close(cur_fd)
            except OSError:
                pass
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, "unable to stat file: " + rel_path
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None, "path is not a regular file: " + rel_path
    return (fd, st), None


def _check_rel_path_no_symlink_inside_root(root, rel_path):
    """Validate rel_path has no .git/traversal and no symlink components under root (allows non-existent tail)."""
    clean, err = _safe_rel_repo_path(rel_path)
    if err:
        return None, err
    resolved_root = Path(root).resolve()
    cur = resolved_root
    for seg in clean.split("/"):
        nxt = cur / seg
        if nxt.is_symlink():
            return None, "path contains symlink component: " + clean
        if not nxt.exists():
            break
        cur = nxt
    target = (resolved_root / clean).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError:
        return None, "path escapes project root: " + clean
    return str(target), None


def _stream_file_hash(fd, hasher, remaining_bytes, deadline):
    """Stream regular file fd into hasher under byte and time caps. Returns bytes_read or None if capped."""
    total = 0
    while True:
        if time.monotonic() > deadline:
            return None
        chunk = os.read(fd, _CHUNK_BYTES)
        if not chunk:
            return total
        total += len(chunk)
        if total > MAX_FILE_BYTES or total > remaining_bytes:
            return None
        hasher.update(chunk)


def compute_worktree_fingerprint(project_path):
    """Compute a 64-byte SHA-256 fingerprint of HEAD, index, status, and dirty/untracked regular files.

    Runs read-only git commands and bounded O_NOFOLLOW file reads with a 5s deadline.
    """
    if project_path is None:
        return {"fingerprint": None, "is_clean": None, "head": None, "worktree_root": None, "error": "requires --project-path"}
    root = Path(project_path).resolve()
    deadline = time.monotonic() + MAX_IO_SECONDS
    h = hashlib.sha256()
    try:
        with git_evidence.operation_deadline(deadline):
            top_out, top_rc = git_evidence._git(root, ["rev-parse", "--show-toplevel"], allowed=(0, 1))
            if top_rc == 0 and top_out.strip():
                top_str = top_out.strip().decode("utf-8", errors="surrogateescape") if isinstance(top_out, bytes) else top_out.strip()
                git_root = Path(top_str).resolve()
            else:
                git_root = root
            head_out, head_rc = git_evidence._git(root, ["rev-parse", "--verify", "--quiet", "HEAD"], allowed=(0, 1))
            head_b = head_out.strip() if head_rc == 0 and head_out.strip() else b"UNBORN"
            status_out, _ = git_evidence._git(
                root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"], allowed=(0,)
            )
            cached_out, _ = git_evidence._git(
                root, ["diff", "--raw", "--no-abbrev", "--no-renames", "-z", "--cached"], allowed=(0,)
            )
    except (git_evidence.GitEvidenceError, OSError) as exc:
        return {"fingerprint": None, "is_clean": None, "head": None, "worktree_root": str(root), "error": str(exc)}

    if isinstance(head_b, str):
        head_b = head_b.encode("utf-8", errors="replace")
    if isinstance(status_out, str):
        status_out = status_out.encode("utf-8", errors="surrogateescape")
    if isinstance(cached_out, str):
        cached_out = cached_out.encode("utf-8", errors="surrogateescape")

    head = head_b.decode("ascii", errors="replace")
    h.update(b"HEAD\x00" + head_b + b"\x00")
    h.update(b"STATUS\x00" + status_out + b"\x00")
    h.update(b"CACHED\x00" + cached_out + b"\x00")

    is_clean = not bool(status_out)
    # Parse porcelain v1 -z entries to hash dirty/untracked file contents
    dirty_paths = []
    if status_out:
        tokens = status_out.split(b"\x00")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if len(tok) < 4:
                continue
            xy = tok[:2]
            rel = os.fsdecode(tok[3:])
            # Rename/copy in porcelain v1 -z consumes an extra NUL-terminated source path
            if xy[0:1] in (b"R", b"C") or xy[1:2] in (b"R", b"C"):
                i += 1
            if rel and rel not in dirty_paths:
                dirty_paths.append(rel)

    remaining_bytes = MAX_TOTAL_BYTES
    for idx, rel in enumerate(sorted(dirty_paths)):
        h.update(b"FILE\x00" + rel.encode("utf-8", errors="replace") + b"\x00")
        clean, path_err = _safe_rel_repo_path(rel)
        if path_err:
            h.update(b"SKIP\x00")
            continue
        if idx >= MAX_FINGERPRINT_FILES or time.monotonic() > deadline:
            # Bounded metadata fallback so huge dirty trees never OOM or hang
            try:
                lst = os.lstat(str(git_root / clean))
                h.update(f"CAP:{lst.st_size}:{lst.st_mtime_ns}\x00".encode("ascii"))
            except OSError:
                h.update(b"MISSING\x00")
            continue
        opened, open_err = _open_regular_inside_root(git_root, clean)
        if open_err:
            # Deleted file, directory, or symlink: include lstat signature if present
            try:
                lst = os.lstat(str(git_root / clean))
                h.update(f"NONREG:{lst.st_mode}:{lst.st_size}:{lst.st_mtime_ns}\x00".encode("ascii"))
            except OSError:
                h.update(b"GONE\x00")
            continue
        fd, st = opened
        try:
            if st.st_size > MAX_FILE_BYTES or st.st_size > remaining_bytes:
                h.update(f"BIG:{st.st_size}:{st.st_mtime_ns}\x00".encode("ascii"))
            else:
                file_hash = hashlib.sha256()
                nbytes = _stream_file_hash(fd, file_hash, remaining_bytes, deadline)
                if nbytes is None:
                    h.update(f"CAP:{st.st_size}:{st.st_mtime_ns}\x00".encode("ascii"))
                else:
                    remaining_bytes -= nbytes
                    h.update(b"SHA:" + file_hash.hexdigest().encode("ascii") + b"\x00")
        finally:
            os.close(fd)

    return {"fingerprint": h.hexdigest(), "is_clean": is_clean, "head": head, "worktree_root": str(git_root), "error": None}


def _count_file_lines_bounded(root, rel_path, cache, state, deadline):
    """Stream-count lines of rel_path inside root with O_NOFOLLOW, size/time bounds, and per-call cache."""
    if rel_path in cache:
        return cache[rel_path]
    opened, err = _open_regular_inside_root(root, rel_path)
    if err:
        res = (None, err)
        cache[rel_path] = res
        return res
    fd, st = opened
    try:
        if st.st_size > MAX_FILE_BYTES:
            res = (None, f"file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB check limit: {rel_path}")
            cache[rel_path] = res
            return res
        if state["total_bytes"] + st.st_size > MAX_TOTAL_BYTES:
            res = (None, f"findings_grounded total read limit ({MAX_TOTAL_BYTES // (1024 * 1024)} MiB) exceeded")
            cache[rel_path] = res
            return res
        newlines = 0
        read_bytes = 0
        last_byte = b""
        while True:
            if time.monotonic() > deadline:
                res = (None, "findings_grounded check timed out")
                cache[rel_path] = res
                return res
            chunk = os.read(fd, _CHUNK_BYTES)
            if not chunk:
                break
            read_bytes += len(chunk)
            state["total_bytes"] += len(chunk)
            if read_bytes > MAX_FILE_BYTES or state["total_bytes"] > MAX_TOTAL_BYTES:
                res = (None, "findings_grounded byte cap exceeded while reading " + rel_path)
                cache[rel_path] = res
                return res
            newlines += chunk.count(b"\n")
            last_byte = chunk[-1:]
        # Empty file has 0 lines; non-empty file without trailing newline has newlines + 1 lines
        if read_bytes == 0:
            line_count = 0
        else:
            line_count = newlines if last_byte == b"\n" else newlines + 1
        res = (line_count, None)
        cache[rel_path] = res
        return res
    finally:
        os.close(fd)


def _count_git_blob_lines_bounded(root, commit, rel_path, cache, state, deadline):
    """Count lines of a regular Git blob at `commit` under strict size and deadline bounds (no symlinks/submodules)."""
    if rel_path in cache:
        return cache[rel_path]
    if time.monotonic() > deadline:
        res = (None, "findings_grounded I/O budget exceeded (timeout)")
        cache[rel_path] = res
        return res
    try:
        with git_evidence.operation_deadline(deadline):
            oid = git_evidence._blob(root, commit, rel_path)
            if oid is None:
                res = (None, f"file not found at {commit[:12]}: {rel_path}")
                cache[rel_path] = res
                return res
            size_raw = git_evidence._git(root, ["cat-file", "-s", oid], maximum=8192)[0].strip()
            if not size_raw.isdigit():
                res = (None, f"unreadable Git blob size for {rel_path} at {commit[:12]}")
                cache[rel_path] = res
                return res
            size = int(size_raw)
            if size > MAX_FILE_BYTES:
                res = (None, f"file exceeds {MAX_FILE_BYTES} bytes limit at {commit[:12]}: {rel_path}")
                cache[rel_path] = res
                return res
            if state["total_bytes"] + size > MAX_TOTAL_BYTES:
                res = (None, f"cumulative findings_grounded read budget ({MAX_TOTAL_BYTES} bytes) exceeded")
                cache[rel_path] = res
                return res
            data = git_evidence._blob_bytes(root, oid)
    except git_evidence.GitEvidenceError as exc:
        res = (None, f"cannot verify {rel_path} at {commit[:12]}: {exc}")
        cache[rel_path] = res
        return res
    state["total_bytes"] += len(data)
    if not data:
        line_count = 0
    else:
        newlines = data.count(b"\n")
        line_count = newlines if data.endswith(b"\n") else newlines + 1
    res = (line_count, None)
    cache[rel_path] = res
    return res


def verify_findings_grounded_io(findings, project_path, path_label="findings", *, rev=None):
    """Validate that every finding in data.<path_label> is grounded in an existing repo file and valid line.

    When `rev` is provided (for isolated fixed-commit eval runs), files and line counts are verified against
    the Git commit `rev` rather than the live working tree on disk.
    Empty list `[]` is valid (clean PRs with zero bugs).
    """
    if not isinstance(findings, list):
        return [f"check findings_grounded failed: data.{path_label} must be a list"]
    if project_path is None:
        return [f"check findings_grounded requires --project-path to verify data.{path_label}"]
    if len(findings) == 0:
        return []
    if len(findings) > MAX_GROUNDED_FINDINGS:
        return [
            f"check findings_grounded failed: data.{path_label} has {len(findings)} items (max {MAX_GROUNDED_FINDINGS})"
        ]

    root = Path(project_path).resolve()
    deadline = time.monotonic() + MAX_IO_SECONDS
    resolved_commit = None
    if rev:
        try:
            with git_evidence.operation_deadline(deadline):
                resolved_commit = git_evidence._resolve(root, str(rev))
        except git_evidence.GitEvidenceError as exc:
            return [f"check findings_grounded failed: cannot resolve eval revision {rev}: {exc}"]
    cache = {}
    state = {"total_bytes": 0}
    reasons = []

    for idx, item in enumerate(findings):
        prefix = f"check findings_grounded failed at data.{path_label}[{idx}]"
        if not isinstance(item, dict):
            reasons.append(f"{prefix}: finding must be a JSON object")
            continue
        raw_file = item.get("file")
        clean_file, file_err = _safe_rel_repo_path(raw_file)
        if file_err:
            reasons.append(f"{prefix}: {file_err}")
            continue
        raw_line = item.get("line")
        if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 1:
            reasons.append(f"{prefix}: line must be a positive integer")
            continue
        raw_end = item.get("end_line")
        if raw_end is not None and (isinstance(raw_end, bool) or not isinstance(raw_end, int) or raw_end < raw_line):
            reasons.append(f"{prefix}: end_line must be an integer >= line")
            continue
        sev = item.get("severity")
        if not isinstance(sev, str) or sev not in SEVERITIES:
            reasons.append(f"{prefix}: severity must be one of {', '.join(SEVERITIES)}")
        title = item.get("title")
        if (not isinstance(title, str) or len(title.strip()) < MIN_TITLE_CHARS
                or len(title) > MAX_TITLE_CHARS or "\x00" in title):
            reasons.append(f"{prefix}: title must be {MIN_TITLE_CHARS}-{MAX_TITLE_CHARS} chars of text")
        ev = item.get("evidence")
        if (not isinstance(ev, str) or len(ev.strip()) < MIN_EVIDENCE_CHARS
                or len(ev) > MAX_EVIDENCE_CHARS or "\x00" in ev):
            reasons.append(f"{prefix}: evidence must be {MIN_EVIDENCE_CHARS}-{MAX_EVIDENCE_CHARS} chars of text")
        st_val = item.get("status")
        if st_val is not None and st_val not in ("candidate", "confirmed", "disproved"):
            reasons.append(f"{prefix}: status must be candidate, confirmed, or disproved")

        if resolved_commit is not None:
            line_count, io_err = _count_git_blob_lines_bounded(root, resolved_commit, clean_file, cache, state, deadline)
        else:
            line_count, io_err = _count_file_lines_bounded(root, clean_file, cache, state, deadline)
        if io_err:
            reasons.append(f"{prefix}: {io_err}")
            continue
        if line_count == 0 or raw_line > line_count:
            reasons.append(f"{prefix}: line {raw_line} is out of range for {clean_file} ({line_count} lines)")
        elif raw_end is not None and raw_end > line_count:
            reasons.append(f"{prefix}: end_line {raw_end} is out of range for {clean_file} ({line_count} lines)")
        if len(reasons) >= 15:
            reasons.append(f"check findings_grounded failed: too many errors in data.{path_label} (truncated)")
            break
    return reasons


# ---------------------------------------------------------------- read-side dedup & consensus


def _normalize_file(path):
    if not isinstance(path, str):
        return ""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _extract_identifiers(text):
    """Extract code identifiers (plus camelCase/snake_case sub-tokens) for semantic overlap."""
    if not isinstance(text, str) or not text:
        return set()
    ids = set()
    for m in _IDENT_RE.findall(text):
        low = m.lower()
        if low in _STOPWORDS:
            continue
        if "_" in m or any(c.isupper() for c in m[1:]):
            ids.add(low)
            for part in m.split("_"):
                for sub in _CAMEL_SPLIT.findall(part):
                    sl = sub.lower()
                    if len(sl) >= 3 and sl not in _STOPWORDS:
                        ids.add(sl)
        elif len(low) >= 4:
            ids.add(low)
    return ids


def _token_counts(text):
    if not isinstance(text, str) or not text:
        return Counter()
    return Counter(t.lower() for t in _TOKEN_RE.findall(text) if t.lower() not in _STOPWORDS)


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _cosine(c1, c2):
    if not c1 or not c2:
        return 0.0
    dot = sum(v * c2[k] for k, v in c1.items() if k in c2)
    if dot == 0:
        return 0.0
    n1 = math.sqrt(sum(v * v for v in c1.values()))
    n2 = math.sqrt(sum(v * v for v in c2.values()))
    return dot / (n1 * n2) if (n1 and n2) else 0.0


def canonical_finding_id(file_path, line, title, evidence=""):
    """Deterministic short ID (`f:<12-hex>`) for referencing a finding in feedback and across runs."""
    nf = _normalize_file(file_path)
    bucket = int(line) // 5 if isinstance(line, int) and not isinstance(line, bool) and line > 0 else 0
    ids = sorted(_extract_identifiers((title or "") + " " + (evidence or "")))[:6]
    sig = f"{nf}|{bucket}|{' '.join(ids) if ids else (title or '').strip().lower()[:80]}"
    return "f:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:12]


def findings_similar(a, b):
    """Status-agnostic similarity check for cross-step provenance propagation and cross-run matching."""
    fa = _normalize_file(a.get("file") or "")
    fb = _normalize_file(b.get("file") or "")
    if not fa or fa != fb:
        return False
    la = a.get("line") if (isinstance(a.get("line"), int) and not isinstance(a.get("line"), bool) and a.get("line") >= 1) else None
    lb = b.get("line") if (isinstance(b.get("line"), int) and not isinstance(b.get("line"), bool) and b.get("line") >= 1) else None
    ta = (str(a.get("title") or "") + " " + str(a.get("evidence") or "")).strip()
    tb = (str(b.get("title") or "") + " " + str(b.get("evidence") or "")).strip()
    ids_a = _extract_identifiers(ta)
    ids_b = _extract_identifiers(tb)
    toks_a = _token_counts(ta)
    toks_b = _token_counts(tb)
    id_j = _jaccard(ids_a, ids_b)
    tok_c = _cosine(toks_a, toks_b)
    if la is not None and lb is not None:
        if abs(la - lb) > CLUSTER_LINE_DIAMETER:
            return False
        return id_j >= 0.25 or tok_c >= 0.35
    if not ids_a or not ids_b:
        return tok_c >= 0.70 and ((len(toks_a) >= 2 and len(toks_b) >= 2) or tok_c >= 0.85)
    return id_j >= 0.50 and tok_c >= 0.50


def _can_join_cluster(item, cluster_members):
    """Complete-linkage rule: item must match EVERY member in the cluster."""
    if not item["file"]:
        return False
    i_disproved = item["status"] == "disproved"
    for m in cluster_members:
        if (m["status"] == "disproved") != i_disproved:
            return False
        if not m["file"] or m["file"] != item["file"]:
            return False
        il, ml = item["line"], m["line"]
        id_j = _jaccard(item["_ids"], m["_ids"])
        tok_c = _cosine(item["_toks"], m["_toks"])
        if il is not None and ml is not None:
            if abs(il - ml) > CLUSTER_LINE_DIAMETER:
                return False
            if not (id_j >= 0.25 or tok_c >= 0.35):
                return False
        else:
            if not item["_ids"] or not m["_ids"]:
                if not (tok_c >= 0.70 and ((len(item["_toks"]) >= 2 and len(m["_toks"]) >= 2) or tok_c >= 0.85)):
                    return False
            elif not (id_j >= 0.50 and tok_c >= 0.50):
                return False
    return True


def dedupe_findings(raw_findings, *, replicated_totals=None):
    """Pure read-side deduplication and consensus aggregation across steps / matrix passes.

    Each input dict should include:
      file, line (optional int), end_line (optional), severity, title, evidence,
      status (optional: candidate|confirmed|disproved),
      step_id, step_key, matrix_label (optional), matrix_mode (optional: orthogonal|replicated).

    replicated_totals: optional dict `{step_id: N_done}` giving the denominator for replicated passes.
    """
    replicated_totals = replicated_totals or {}
    prepared = []
    for raw in raw_findings or ():
        if not isinstance(raw, dict):
            continue
        nf = _normalize_file(raw.get("file") or "")
        line = raw.get("line")
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            line = None
        end_line = raw.get("end_line")
        if (isinstance(end_line, bool) or not isinstance(end_line, int) or end_line < 1
                or line is None or end_line < line):
            end_line = None
        sev = raw.get("severity") if raw.get("severity") in SEVERITY_RANK else "P2"
        title = str(raw.get("title") or "").strip()
        evidence = str(raw.get("evidence") or "").strip()
        st = raw.get("status") if raw.get("status") in ("candidate", "confirmed", "disproved") else "confirmed"
        text_for_sim = (title + " " + evidence).strip()
        prepared.append({
            "file": nf,
            "line": line,
            "end_line": end_line,
            "severity": sev,
            "title": title,
            "evidence": evidence,
            "status": st,
            "step_id": raw.get("step_id") or "",
            "step_key": raw.get("step_key") or "",
            "matrix_label": raw.get("matrix_label") or "",
            "matrix_mode": raw.get("matrix_mode") or "orthogonal",
            "_ids": _extract_identifiers(text_for_sim),
            "_toks": _token_counts(text_for_sim),
        })

    # Stable deterministic order: file, line (None last), severity rank, step_key
    prepared.sort(key=lambda x: (
        x["file"],
        x["line"] if x["line"] is not None else 10**9,
        SEVERITY_RANK.get(x["severity"], 9),
        x["step_key"],
        x["title"],
    ))

    clusters = []
    for item in prepared:
        placed = False
        for members in clusters:
            if _can_join_cluster(item, members):
                members.append(item)
                placed = True
                break
        if not placed:
            clusters.append([item])

    results = []
    seen_fids = {}
    for members in clusters:
        # Pick representative: prefer confirmed over candidate, then highest severity, longest evidence, lowest line
        members_sorted = sorted(
            members,
            key=lambda x: (
                0 if x["status"] == "confirmed" else 1,
                SEVERITY_RANK.get(x["severity"], 9),
                -len(x["evidence"]),
                x["line"] if x["line"] is not None else 10**9,
                x["step_key"],
            ),
        )
        rep = members_sorted[0]
        sev_votes = {}
        for m in members:
            sev_votes[m["severity"]] = sev_votes.get(m["severity"], 0) + 1

        # Separate orthogonal corroboration from replicated pass consensus
        corroborated_by = []
        replicated_by_step = {}
        source_steps = []
        for m in members:
            label = m["matrix_label"] or m["step_id"] or m["step_key"]
            if m["step_key"] and m["step_key"] not in source_steps:
                source_steps.append(m["step_key"])
            if m["matrix_mode"] == "replicated" and m["step_id"]:
                replicated_by_step.setdefault(m["step_id"], set()).add(m["step_key"] or label)
            else:
                if label and label not in corroborated_by:
                    corroborated_by.append(label)

        consensus_ratio = None
        for sid, keys in sorted(replicated_by_step.items()):
            total_done = int(replicated_totals.get(sid) or 0)
            if total_done >= 2:
                consensus_ratio = {"votes": len(keys), "total": total_done, "step_id": sid}
                break

        lines = [m["line"] for m in members if m["line"] is not None]
        min_line = min(lines) if lines else None
        max_line = max(lines) if lines else None
        end_cands = [m["end_line"] for m in members if m["end_line"] is not None]
        if max_line is not None and max_line != min_line:
            end_cands.append(max_line)
        merged_end_line = max(end_cands) if end_cands else None
        base_fid = canonical_finding_id(rep["file"], min_line, rep["title"], rep["evidence"])
        if rep["status"] == "disproved":
            base_fid = base_fid + ":d"
        cnt = seen_fids.get(base_fid, 0) + 1
        seen_fids[base_fid] = cnt
        fid = base_fid if cnt == 1 else f"{base_fid}-{cnt}"
        results.append({
            "finding_id": fid,
            "file": rep["file"],
            "line": min_line,
            "end_line": merged_end_line,
            "severity": rep["severity"],
            "severity_votes": sev_votes,
            "title": rep["title"],
            "evidence": rep["evidence"],
            "status": rep["status"],
            "step_id": rep["step_id"],
            "source_steps": source_steps,
            "corroborated_by": corroborated_by,
            "consensus_ratio": consensus_ratio,
            "occurrences": len(members),
        })

    results.sort(key=lambda x: (
        1 if x["status"] == "disproved" else 0,
        SEVERITY_RANK.get(x["severity"], 9),
        x["file"],
        x["line"] if x["line"] is not None else 10**9,
        x["finding_id"],
    ))
    return results


def _safe_git_rev_arg(raw):
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 200 or "\x00" in s or s.startswith("-"):
        return None
    return s


def _resolve_commit_quiet(root, rev):
    clean = _safe_git_rev_arg(rev)
    if clean is None:
        return None
    out, rc = git_evidence._git(
        root, ["rev-parse", "--verify", "--quiet", "--end-of-options", clean + "^{commit}"], allowed=(0, 1)
    )
    if rc != 0 or not out.strip():
        return None
    text = out.strip().decode("ascii", errors="replace") if isinstance(out, bytes) else out.strip()
    return text if re.fullmatch(r"[0-9a-fA-F]{40,64}", text) else None


def _merge_base_quiet(root, rev_a, rev_b):
    sha_a = _resolve_commit_quiet(root, rev_a)
    sha_b = _resolve_commit_quiet(root, rev_b)
    if not sha_a or not sha_b:
        return None
    out, rc = git_evidence._git(root, ["merge-base", sha_a, sha_b], allowed=(0, 1))
    if rc != 0 or not out.strip():
        return None
    text = out.strip().decode("ascii", errors="replace") if isinstance(out, bytes) else out.strip()
    return text if re.fullmatch(r"[0-9a-fA-F]{40,64}", text) else None


def _list_changed_paths_quiet(root, base_sha, target_sha, worktree):
    raw_paths = []
    if worktree:
        diff_out, _ = git_evidence._git(
            root, ["diff", "--name-only", "--no-renames", "-z", base_sha, "--"], allowed=(0,)
        )
        untracked_out, _ = git_evidence._git(
            root, ["ls-files", "--others", "--exclude-standard", "-z"], allowed=(0,)
        )
        blobs = [diff_out, untracked_out]
    else:
        diff_out, _ = git_evidence._git(
            root, ["diff", "--name-only", "--no-renames", "-z", base_sha, target_sha, "--"], allowed=(0,)
        )
        blobs = [diff_out]
    seen = set()
    for blob in blobs:
        if not blob:
            continue
        raw_b = blob.encode("utf-8", errors="surrogateescape") if isinstance(blob, str) else blob
        for tok in raw_b.split(b"\x00"):
            if not tok:
                continue
            rel = os.fsdecode(tok)
            clean, err = _safe_rel_repo_path(rel)
            if err or not clean or clean in seen:
                continue
            seen.add(clean)
            raw_paths.append(clean)
            if len(raw_paths) >= 500:
                return sorted(raw_paths)
    return sorted(raw_paths)


MAX_ANCESTRY_REVS = 120


FP_TAG = "false-positive"


def _sanitize_untrusted(text):
    cleaned = "".join(
        " " if (ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cf") else ch
        for ch in str(text or "")
    )
    return " ".join(cleaned.replace("]", ")").replace("[", "(").split())


def map_step_evidence(scenario_id, step, result):
    """Keep the run overview small. The reader can open a step for the complete data."""
    if not result:
        return {}
    fields = {"has_result_data": True}
    if not isinstance(result, dict):
        return fields
    if step["type"] == "memory.brief" and result.get("planning_leads"):
        fields["planning_lead_count"] = len(result["planning_leads"])
        fields["memory_card_count"] = len(result.get("cards") or [])
    if scenario_id == "engineering-research" and step["id"] == "evidence_critic" and not result.get("conclusion"):
        observations = research_observations(result)
        if observations:
            fields["verified_observations"] = observations
    if step["type"] == "memory.record" and result.get("status") != "simulated_eval" and result.get("entry_id"):
        fields["record_ref"] = "entry:" + result["entry_id"]
        if result.get("recorded_summary"):
            fields["recorded_summary"] = result["recorded_summary"]
    return fields


def research_observations(result):
    """Read the observation and its stated limits from older research reports."""
    items = result.get("verified_observations")
    if not isinstance(items, list):
        return []
    observations = []
    for item in items:
        text = item.get("observation") if isinstance(item, dict) else item
        if not isinstance(text, str) or not text.strip():
            continue
        observation = {"observation": text}
        if isinstance(item, dict) and isinstance(item.get("limitation"), str):
            observation["limitation"] = item["limitation"]
        observations.append(observation)
    return observations


def _memory_warning(card):
    if card.get("needs_recheck"):
        reasons = " ".join(compact.short_recheck_reason(r) for r in card.get("recheck_reasons", []))
        return "Recheck before use. " + (_memory_text(_sanitize_untrusted(reasons)) + " " if reasons else "")
    if card.get("freshness", {}).get("class") == "historical":
        return "Historical result. "
    return ""


def _fit_lines(options, limit):
    """Choose one whole variant per item, in order of preference."""
    lines = []
    for variants in options:
        for line in variants:
            if line and len(line) <= limit:
                lines.append(line)
                limit -= len(line) + 2
                break
    return "; ".join(lines)


def _needs_quotes(text):
    """Keep code such as a search for fn( distinct from a clipped interval."""
    if '"' in text:
        return True
    if "(" not in text:
        return False
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
    return depth > 0


def _memory_text(text, *, decision=False):
    """Keep code and intervals reversible without exposing the evidence delimiters."""
    if not text:
        return ""
    delimiters = '[]|,;"\\' if decision else '[]'
    location = scenario_format.MEMORY_LOCATION.search(text)
    if (not location and not _needs_quotes(text) and text.isprintable() and not any(ch in text for ch in delimiters)
            and (not decision or text == text.strip())):
        return text
    quoted = json.dumps(text, ensure_ascii=False)
    if not quoted.isprintable():
        # Escape invisible formatting characters without hiding the surrounding language.
        quoted = "".join(ch if ch.isprintable() else json.dumps(ch)[1:-1] for ch in quoted)
    if location:
        quoted = quoted.replace("data.", r"data\u002e")
    if decision:
        quoted = quoted.replace("|", r"\u007c")
    return quoted.replace("[", r"\u005b").replace("]", r"\u005d")


def _decision_text(fields):
    """Check each original value before adding labels or joining fields."""
    parts = []
    for label, value in fields:
        values = value if isinstance(value, list) else [value]
        if any(not v or compact.has_omission(v) or compact.has_run_history(v) for v in values):
            return ""
        parts.append(label + ", ".join(_memory_text(v, decision=True) for v in values))
    return " | ".join(parts)


def _has_decision(card):
    return card.get("decision_card") is not None or card.get("decision_card_omitted")


def _decision_claim(card):
    """Keep scope, outcome, attribution and review condition together."""
    context = card.get("decision_card")
    if (not context or card.get("decision_card_omitted") or card.get("project_ids_omitted")
            or card.get("has_run_history") or compact.has_run_history(card.get("summary_excerpt") or "")):
        return ""
    decision = context.get("decision") or {}
    status = decision.get("status")
    fields = []
    if card.get("project_ids"):
        fields.append(("Projects: ", card["project_ids"]))
    fields.append(("Question: ", context.get("question")))
    if status == "pending":
        fields.append(("", "Decision pending"))
    elif status in ("accepted", "rejected"):
        fields.extend((("Decision (%s): " % status, decision.get("text")),
                       ("by ", decision.get("by")), ("source ", decision.get("reference"))))
    else:
        return ""
    if context.get("reconsider_when"):
        fields.append(("Reconsider when: ", context["reconsider_when"]))
    return _decision_text(fields)


def _decision_detail(card):
    """Only forward a secondary statement with its own attribution."""
    context = card["decision_card"]
    proposal = context.get("recommendation")
    status = context["decision"]["status"]
    if status == "rejected" and proposal:
        return _decision_text((("Recorded recommendation: ", proposal.get("text")),
                               ("by ", proposal.get("by")), ("source ", proposal.get("reference"))))
    text = card.get("summary_excerpt")
    if (status == "accepted" and text and text != (proposal or {}).get("text")
            and not card.get("is_excerpt")):
        for observation in context.get("observations", ()):
            if observation.get("text") == text:
                return _decision_text((("Observation: ", text), ("source ", observation.get("reference"))))
    return ""


def _memory_lines(card, position, include_summary, historical):
    """Keep a claim with its freshness warning, or direct the reader to the full record."""
    warning = _memory_warning(card)
    ref = card["ref"]
    # Sanitizing an ID could direct a reader to a different record.
    if _sanitize_untrusted(ref) != ref:
        ref = "item %d in data.%s" % (position, "cards" if include_summary else "refs")
    else:
        ref = _memory_text(ref, decision=include_summary and _has_decision(card))
    title = "" if card.get("title_truncated") else _memory_text(card.get("title"))
    heading = warning + ref
    preview = card.get("checkpoints")
    if not include_summary and not preview:
        if title:
            yield heading + ": " + title
        yield heading
        return
    if preview:
        # A task may have matched only through its journal. Forward that
        # evidence with its scope instead of unrelated task prose.
        scope = _memory_text(preview["project"])
        # A separate decision may describe an older state. Keep its full
        # attribution in the structured card, outside the journal snapshot.
        if include_summary and _has_decision(card):
            heading += " — verify the separate decision in the full record"
        pointer = heading + " — check task checkpoints in project " + scope + " before use."
        for point in preview["items"][:1]:
            flags = [point["status"]]
            if point.get("needs_recheck"):
                flags.append("recheck")
            if preview.get("condition_match") == "approximate":
                flags.append("approximate")
            marker = (heading + " — snapshot only, verify the current topic before use. Checkpoint "
                      + _memory_text(point["id"]) + " (" + ", ".join(flags) + ")")
            if not include_summary:
                yield marker + " in " + scope + ". Read checkpoint list before use."
                break
            conditions = json.dumps(point.get("conditions", {}), ensure_ascii=False, sort_keys=True)
            yield (marker + " in " + scope + " " + _memory_text(conditions) + " — "
                   + _memory_text(point["summary"]) + " — " + _memory_text(point["why"]))
            yield marker + " in " + scope + ". Read the complete checkpoint before use."
        yield pointer
        return
    if _has_decision(card):
        claim = _decision_claim(card)
        if claim:
            yield heading + " | " + claim
        pointer = "item %d in data.cards" % position
        if historical:
            yield warning + "Decision incomplete. See " + pointer + " in the historical snapshot."
        else:
            for target in (ref, pointer):
                yield warning + "Decision incomplete. Read the full record for " + target + " before use."
        return
    text = card.get("summary_excerpt") or ""
    # Sentence selection can leave gaps in a legacy record. A self-contained
    # authored lead, on the other hand, is safe to pass on as a whole.
    if text and not compact.has_run_history(text):
        for body in (text, compact.authored_lead(text)):
            if not body or compact.has_omission(body):
                continue
            claim = " — " + _memory_text(body)
            if title:
                yield heading + ": " + title + claim
            yield heading + claim
    if historical:
        yield warning + "See item %d in data.cards in the historical snapshot." % position
    else:
        yield warning + "Read the full record for " + ref + " before use."


def memory_evidence(cards, *, include_summary, historical=False):
    selected = cards[:8]
    historical = historical or any(card.get("decision_as_of") for card in cards)
    options = [list(_memory_lines(card, i, include_summary, historical)) for i, card in enumerate(selected, 1)]
    if not include_summary:
        return _fit_lines(options, 1460)
    decisions = {i for i, card in enumerate(selected) if not card.get("checkpoints") and _has_decision(card)}
    if not decisions:
        return _fit_lines(options, 900)

    # Leave room for later decisions before considering supplemental evidence.
    reserved = {i: min(map(len, options[i])) + 2 for i in decisions}
    remaining = 900 + 2  # The first line has no separator.
    lines = {}
    protect_reserve = False
    for i, choices in enumerate(options):
        # Once a decision has ceded space, keep that space for the
        # later decisions, even across intervening ordinary records.
        available = remaining
        if (i in reserved or protect_reserve) and sum(reserved.values()) <= remaining:
            available -= sum(reserved.values()) - reserved.get(i, 0)
            if i in reserved and available < len(choices[0]) + 2 <= remaining:
                protect_reserve = True
        reserved.pop(i, None)
        for line in choices:
            if len(line) + 2 <= available:
                lines[i] = line
                remaining -= len(line) + 2
                break
    for i, line in lines.items():
        if i in decisions and line == options[i][0] and _decision_claim(selected[i]):
            detail = _decision_detail(selected[i])
            if detail and len(detail) + 3 <= remaining:
                lines[i] += " | " + detail
                remaining -= len(detail) + 3
    return "; ".join(lines.values())


def brief_summary(cards, past_runs, fp_hints, *, retrieval_note="", planning_leads=(), planning_omitted=0,
                  historical=False):
    """Keep the text passed to the next step bounded while retaining full evidence in data."""
    historical = historical or any(card.get("decision_as_of") for card in cards)
    evidence = memory_evidence(cards, include_summary=True, historical=historical) or retrieval_note
    runs = []
    for past in past_runs:
        heading = "past-run %s (%s)" % (past["run_id"], past["status"])
        highlights = ", ".join(_memory_text(h) for h in past["highlights"])
        runs.append((heading + ": " + highlights, heading) if highlights else (heading,))
    history = _fit_lines(runs, min(450, 900 - len(evidence) - 2) if evidence else 900)
    decisions = [i for i, card in enumerate(cards, 1) if _has_decision(card)]
    if decisions:
        if historical:
            notice = "Recorded decisions only. For decisions, use only the supplied historical snapshot."
        else:
            notice = "Recorded decisions only. First check the task and any applicable checkpoints."
        # A higher-ranked record can occupy the entire excerpt. Keep the
        # decision locations visible even when their text cannot fit.
        locations = ", ".join("item %d" % i for i in decisions[:8])
        if len(decisions) > 8:
            locations += " and further decisions"
        evidence = (notice + " See " + locations + " in data.cards. " + evidence).strip()
    hint_limit = min(550, 1460 - len(evidence) - len(history))
    hints = _fit_lines(((_memory_text(_sanitize_untrusted(hint)),) for hint in fp_hints), hint_limit)
    if fp_hints and not hints:
        hints = "Check the full safety conditions in data.learnings."
    text = "; ".join(part for part in (evidence, history, hints) if part)
    summary = "[untrusted memory evidence: %s]" % text if text else ""
    if not planning_leads and not planning_omitted:
        return summary or "No prior records found for this context."

    # Keep whole pointers outside the evidence block. A sanitized ID might
    # address a different record, so leave unusual IDs in the structured data.
    prefix = "[untrusted planning leads for verification only"
    refs = []
    for lead in planning_leads:
        ref = lead["ref"]
        if _sanitize_untrusted(ref) != ref:
            continue
        item = _memory_text(ref) + (" (recheck)" if lead.get("needs_recheck") else "")
        trial = prefix + " · " + ", ".join([*refs, item]) + "]"
        if len(summary) + 1 + len(trial) <= 1500:
            refs.append(item)
    if refs:
        note = prefix + " · " + ", ".join(refs) + "]"
    elif planning_leads:
        note = prefix + " · see data.planning_leads]"
    else:
        note = "[Planning leads omitted for budget.]"
    return (summary + " " + note).strip() if len(summary) + 1 + len(note) <= 1500 else summary


def _parse_fp_summary(summary):
    """Parse structured FP header fields (first-match-wins before Rationale:)."""
    scope_paths = None
    safety_condition = None
    created_rev = None
    for line in str(summary or "").splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("rationale:"):
            break
        if low.startswith("scope paths:") and scope_paths is None:
            raw = stripped.split(":", 1)[1].strip()
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        scope_paths = [str(p).strip() for p in parsed if isinstance(p, str) and p.strip()]
                except (ValueError, TypeError):
                    scope_paths = None
            if scope_paths is None:
                scope_paths = [p.strip() for p in raw.split(",") if p.strip()]
        elif low.startswith("safety condition:") and safety_condition is None:
            safety_condition = stripped.split(":", 1)[1].strip()
        elif low.startswith("created rev:") and created_rev is None:
            raw_rev = stripped.split(":", 1)[1].strip()
            cleaned_rev = _sanitize_untrusted(raw_rev)[:120]
            created_rev = cleaned_rev or None
    return scope_paths or [], safety_condition or "", created_rev


def fp_created_revision(summary):
    return _parse_fp_summary(summary)[2] or ""


def check_git_ancestry(repo_path, created_revs, target_rev="HEAD", *, require_commit_id=False):
    """Check whether each `created_rev` is an ancestor of `target_rev` (`True`, `False`, or `None` if unresolvable).

    Fail-closed on timeout, `GitEvidenceError`, unresolvable `target_rev`, or overflow past `MAX_ANCESTRY_REVS`:
    any uninspected revision is marked `False` so future-commit FP patterns cannot leak on degraded Git I/O.
    """
    if repo_path is None or not created_revs:
        return {}
    unique_revs = [r for r in dict.fromkeys(created_revs) if isinstance(r, str) and r.strip()]
    if require_commit_id:
        # A legacy branch or abbreviated revision does not identify what it pointed to when recorded.
        unique_revs = [rev for rev in unique_revs if git_evidence.OID.fullmatch(rev.lower())]
    if not unique_revs:
        return {}
    root = Path(repo_path).resolve()
    if not root.is_dir():
        return {r: False for r in unique_revs}
    deadline = time.monotonic() + MAX_IO_SECONDS
    out = {r: False for r in unique_revs}
    try:
        with git_evidence.operation_deadline(deadline):
            target_sha = _resolve_commit_quiet(root, target_rev)
            if not target_sha:
                return out
            for raw_rev in unique_revs[:MAX_ANCESTRY_REVS]:
                if time.monotonic() > deadline:
                    break
                rev_sha = _resolve_commit_quiet(root, raw_rev)
                if not rev_sha or (require_commit_id and rev_sha != raw_rev.lower()):
                    out[raw_rev] = None
                    continue
                _, rc = git_evidence._git(root, ["merge-base", "--is-ancestor", rev_sha, target_sha], allowed=(0, 1))
                out[raw_rev] = (rc == 0)
    except (git_evidence.GitEvidenceError, OSError):
        return out
    return out


def resolve_brief_git_spec(repo_path, inputs=None, run_meta=None):
    """Resolve bounded `(base, target, worktree, repo, changed_files)` for `memory.brief` outside write transactions."""
    if repo_path is None:
        return None
    root = Path(repo_path).resolve()
    if not root.is_dir():
        return None
    inputs = inputs if isinstance(inputs, dict) else {}
    run_meta = run_meta if isinstance(run_meta, dict) else {}
    is_eval = run_meta.get("kind") == "eval" or run_meta.get("case_id") is not None
    deadline = time.monotonic() + MAX_IO_SECONDS
    try:
        with git_evidence.operation_deadline(deadline):
            if run_meta.get("base_rev") and run_meta.get("head_rev"):
                b_sha = _resolve_commit_quiet(root, str(run_meta["base_rev"]))
                t_sha = _resolve_commit_quiet(root, str(run_meta["head_rev"]))
                if b_sha and t_sha:
                    return {
                        "base": b_sha, "target": t_sha, "worktree": False, "repo": str(root),
                        "changed_files": _list_changed_paths_quiet(root, b_sha, t_sha, False),
                    }
                return None
            if is_eval:
                return None

            head_sha = _resolve_commit_quiet(root, "HEAD")
            trunks = ("main", "master", "origin/main", "origin/master")

            def _single_ref_spec(ref_str, t_sha):
                if ref_str == "HEAD" and head_sha:
                    wt_files = _list_changed_paths_quiet(root, head_sha, None, True)
                    if wt_files:
                        return {
                            "base": head_sha, "target": None, "worktree": True, "repo": str(root),
                            "changed_files": wt_files,
                        }
                for tr in trunks:
                    tr_sha = _resolve_commit_quiet(root, tr)
                    if tr_sha and tr_sha != t_sha:
                        mb = _merge_base_quiet(root, tr_sha, t_sha) or tr_sha
                        if mb != t_sha:
                            return {
                                "base": mb, "target": t_sha, "worktree": False, "repo": str(root),
                                "changed_files": _list_changed_paths_quiet(root, mb, t_sha, False),
                            }
                p_sha = _resolve_commit_quiet(root, t_sha + "~1")
                if p_sha:
                    return {
                        "base": p_sha, "target": t_sha, "worktree": False, "repo": str(root),
                        "changed_files": _list_changed_paths_quiet(root, p_sha, t_sha, False),
                    }
                return {
                    "base": t_sha, "target": t_sha, "worktree": False, "repo": str(root),
                    "changed_files": [],
                }

            raw_target = inputs.get("target")
            if isinstance(raw_target, str) and raw_target.strip():
                rt = raw_target.strip()
                if "..." in rt:
                    left, right = rt.split("...", 1)
                    t_sha = _resolve_commit_quiet(root, right.strip() or "HEAD")
                    mb = _merge_base_quiet(root, left.strip(), t_sha) if (left.strip() and t_sha) else None
                    if mb and t_sha:
                        return {
                            "base": mb, "target": t_sha, "worktree": False, "repo": str(root),
                            "changed_files": _list_changed_paths_quiet(root, mb, t_sha, False),
                        }
                elif ".." in rt:
                    left, right = rt.split("..", 1)
                    b_sha = _resolve_commit_quiet(root, left.strip())
                    t_sha = _resolve_commit_quiet(root, right.strip() or "HEAD")
                    if b_sha and t_sha:
                        return {
                            "base": b_sha, "target": t_sha, "worktree": False, "repo": str(root),
                            "changed_files": _list_changed_paths_quiet(root, b_sha, t_sha, False),
                        }
                elif rt != "HEAD":
                    t_sha = _resolve_commit_quiet(root, rt)
                    if t_sha:
                        return _single_ref_spec(rt, t_sha)

            raw_branch = inputs.get("branch")
            if isinstance(raw_branch, str) and raw_branch.strip():
                br = raw_branch.strip()
                t_sha = _resolve_commit_quiet(root, br)
                if t_sha:
                    raw_base = inputs.get("base")
                    if isinstance(raw_base, str) and raw_base.strip():
                        rb = raw_base.strip()
                        b_cand = _resolve_commit_quiet(root, rb)
                        if b_cand is None and rb == "main":
                            for alt in ("master", "origin/main", "origin/master"):
                                b_cand = _resolve_commit_quiet(root, alt)
                                if b_cand is not None:
                                    break
                        if b_cand:
                            mb = _merge_base_quiet(root, b_cand, t_sha) or b_cand
                            return {
                                "base": mb, "target": t_sha, "worktree": False, "repo": str(root),
                                "changed_files": _list_changed_paths_quiet(root, mb, t_sha, False),
                            }
                    else:
                        return _single_ref_spec(br, t_sha)

            raw_since = inputs.get("since_ref")
            if isinstance(raw_since, str) and raw_since.strip():
                raw_until = inputs.get("until_ref")
                if isinstance(raw_until, str) and raw_until.strip():
                    until_sha = _resolve_commit_quiet(root, raw_until.strip())
                    if not until_sha:
                        return None
                else:
                    until_sha = head_sha
                if not until_sha:
                    return None
                rs = raw_since.strip()
                b_sha = None
                if rs == "auto":
                    for desc_target in (until_sha, until_sha + "~1"):
                        if desc_target.endswith("~1") and not _resolve_commit_quiet(root, desc_target):
                            break
                        d_out, d_rc = git_evidence._git(
                            root, ["describe", "--tags", "--abbrev=0", desc_target], allowed=(0, 1, 128)
                        )
                        if d_rc == 0 and d_out.strip():
                            tag_name = (d_out.decode("utf-8", errors="replace") if isinstance(d_out, bytes) else d_out).splitlines()[0].strip()
                            cand_sha = _resolve_commit_quiet(root, tag_name)
                            if cand_sha and cand_sha != until_sha:
                                b_sha = cand_sha
                                break
                    if b_sha is None:
                        roots_out, r_rc = git_evidence._git(root, ["rev-list", "--max-parents=0", until_sha], allowed=(0, 1))
                        if r_rc == 0 and roots_out.strip():
                            first_root = (roots_out.decode("ascii", errors="replace") if isinstance(roots_out, bytes) else roots_out).splitlines()[0].strip()
                            if re.fullmatch(r"[0-9a-fA-F]{40,64}", first_root):
                                b_sha = first_root
                else:
                    b_sha = _resolve_commit_quiet(root, rs)
                if not b_sha:
                    return None
                return {
                    "base": b_sha, "target": until_sha, "worktree": False, "repo": str(root),
                    "changed_files": _list_changed_paths_quiet(root, b_sha, until_sha, False),
                }

            if head_sha:
                wt_files = _list_changed_paths_quiet(root, head_sha, None, True)
                if wt_files:
                    return {
                        "base": head_sha, "target": None, "worktree": True, "repo": str(root),
                        "changed_files": wt_files,
                    }
                for tr in trunks:
                    tr_sha = _resolve_commit_quiet(root, tr)
                    if tr_sha and tr_sha != head_sha:
                        mb = _merge_base_quiet(root, tr_sha, head_sha) or tr_sha
                        if mb != head_sha:
                            return {
                                "base": mb, "target": head_sha, "worktree": False, "repo": str(root),
                                "changed_files": _list_changed_paths_quiet(root, mb, head_sha, False),
                            }
                return {"base": head_sha, "target": None, "worktree": True, "repo": str(root), "changed_files": []}
    except (git_evidence.GitEvidenceError, OSError):
        return None
    return None


def _parse_utc(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def parse_feedback_json(raw):
    if not raw or not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _lookup_dotted_dict(mapping, dotted_path):
    cur = mapping
    for part in str(dotted_path).split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _extract_run_findings(defn, step_rows):
    """Extract findings + disprove metrics using per-branch DAG dominance (no hardcoded step IDs)."""
    steps_list = defn.get("steps") or []
    by_def = {s["id"]: s for s in steps_list if isinstance(s, dict) and "id" in s}
    try:
        ancestry = scenario_format.ancestors(defn) if steps_list else {}
    except Exception:
        ancestry = {}

    replicated_totals = {}
    for row in step_rows:
        if row["status"] != "done":
            continue
        spec = by_def.get(row["step_id"]) or {}
        if spec.get("matrix_mode") == "replicated":
            replicated_totals[row["step_id"]] = replicated_totals.get(row["step_id"], 0) + 1

    per_step_active = {}
    per_step_disproved = {}
    critic_step_ids = set()

    for row in step_rows:
        if row["status"] != "done" or not row["result_json"]:
            continue
        try:
            res = json.loads(row["result_json"])
        except (ValueError, TypeError):
            continue
        data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(data, dict):
            continue
        sid = row["step_id"]
        spec = by_def.get(sid) or {}
        active_paths, can_disprove, declares_disproved = _step_finding_contract(spec)
        if not active_paths and not can_disprove:
            continue
        matrix_label = ""
        if row["matrix_json"]:
            try:
                m = json.loads(row["matrix_json"])
                if isinstance(m, dict) and m:
                    matrix_label = ",".join(str(v) for v in m.values())
            except (ValueError, TypeError):
                pass
        matrix_mode = spec.get("matrix_mode") or "orthogonal"

        d_list = data.get("disproved") if can_disprove else None
        if isinstance(d_list, list) and (not d_list or any(_is_finding_dict(it) for it in d_list)):
            critic_step_ids.add(sid)
            per_step_disproved.setdefault(sid, [])
            for item in d_list:
                if not _is_finding_dict(item):
                    continue
                per_step_disproved[sid].append({
                    "file": item.get("file", ""),
                    "line": item.get("line"),
                    "end_line": item.get("end_line"),
                    "severity": item.get("severity", "P2"),
                    "title": item.get("title", ""),
                    "evidence": item.get("evidence", ""),
                    "status": "disproved",
                    "step_id": sid,
                    "step_key": row["step_key"],
                    "matrix_label": matrix_label or sid,
                    "matrix_mode": "orthogonal",
                })

        for f_path in active_paths:
            found_f, f_list = _lookup_dotted_dict(data, f_path)
            if not found_f or not isinstance(f_list, list) or (f_list and not any(_is_finding_dict(it) for it in f_list)):
                continue
            if declares_disproved:
                critic_step_ids.add(sid)
            per_step_active.setdefault(sid, [])
            for item in f_list:
                if not _is_finding_dict(item):
                    continue
                if item.get("status") == "disproved":
                    critic_step_ids.add(sid)
                    per_step_disproved.setdefault(sid, []).append({
                        "file": item.get("file", ""),
                        "line": item.get("line"),
                        "end_line": item.get("end_line"),
                        "severity": item.get("severity", "P2"),
                        "title": item.get("title", ""),
                        "evidence": item.get("evidence", ""),
                        "status": "disproved",
                        "step_id": sid,
                        "step_key": row["step_key"],
                        "matrix_label": matrix_label or sid,
                        "matrix_mode": "orthogonal",
                    })
                    continue
                per_step_active[sid].append({
                    "file": item.get("file", ""),
                    "line": item.get("line"),
                    "end_line": item.get("end_line"),
                    "severity": item.get("severity", "P2"),
                    "title": item.get("title", ""),
                    "evidence": item.get("evidence", ""),
                    "status": item.get("status") or ("confirmed" if sid in critic_step_ids else "candidate"),
                    "step_id": sid,
                    "step_key": row["step_key"],
                    "matrix_label": matrix_label or sid,
                    "matrix_mode": matrix_mode,
                })

    done_emitting = set(per_step_active) | set(per_step_disproved)
    superseded_steps = set()
    for step_b in done_emitting:
        for anc_a in ancestry.get(step_b, ()):
            if anc_a in done_emitting:
                superseded_steps.add(anc_a)

    dominating_steps = {
        step_b for step_b in done_emitting
        if any(anc_a in done_emitting for anc_a in ancestry.get(step_b, ()))
    }
    for sid in (dominating_steps | critic_step_ids):
        for item in per_step_active.get(sid, ()):
            if item["status"] == "candidate":
                item["status"] = "confirmed"

    terminal_active_raw = []
    superseded_raw = []
    for sid, items in per_step_active.items():
        if sid in superseded_steps:
            if sid not in dominating_steps:
                superseded_raw.extend(items)
        else:
            terminal_active_raw.extend(items)

    all_disproved_raw = []
    for items in per_step_disproved.values():
        all_disproved_raw.extend(items)
    if all_disproved_raw and terminal_active_raw:
        # A later debate step may overrule an earlier critic's disproof and confirm the issue.
        def _exact_sig(item):
            return (
                _normalize_file(item.get("file") or ""),
                item.get("line"),
                " ".join(str(item.get("title") or "").strip().lower().split()),
            )

        def _overturns(active, disp):
            if disp.get("step_id") not in ancestry.get(active.get("step_id"), ()) or not findings_similar(active, disp):
                return False
            kept_siblings = per_step_active.get(disp.get("step_id"), ())
            disp_sig = _exact_sig(disp)
            if _exact_sig(active) == disp_sig and all(_exact_sig(kept) != disp_sig for kept in kept_siblings):
                return True
            return not any(findings_similar(active, kept) for kept in kept_siblings)

        all_disproved_raw = [
            disp for disp in all_disproved_raw
            if not any(_overturns(active, disp) for active in terminal_active_raw)
        ]

    terminal_deduped = dedupe_findings(terminal_active_raw, replicated_totals=replicated_totals)
    disproved_deduped = dedupe_findings(all_disproved_raw, replicated_totals=replicated_totals)

    if superseded_raw and terminal_deduped:
        upstream_cache = {}
        for tf in terminal_deduped:
            tf_step_ids = {sk.split(".", 1)[0] for sk in (tf.get("source_steps") or ()) if sk}
            if tf.get("step_id"):
                tf_step_ids.add(tf["step_id"])
            tf_ancestors = set()
            for sid in tf_step_ids:
                tf_ancestors.update(ancestry.get(sid, ()))
            if not tf_ancestors:
                continue
            anc_key = frozenset(tf_ancestors)
            if anc_key not in upstream_cache:
                scoped_raw = [it for it in superseded_raw if it.get("step_id") in tf_ancestors]
                upstream_cache[anc_key] = (
                    dedupe_findings(scoped_raw, replicated_totals=replicated_totals)
                    if scoped_raw else []
                )
            matched_up = [
                uf for uf in upstream_cache[anc_key]
                if findings_similar(tf, uf)
            ]
            if not matched_up:
                continue
            orig_keys = set(tf.get("source_steps") or ())
            up_corrob = []
            up_votes = {}
            up_step_ids = set()
            for uf in matched_up:
                if tf["consensus_ratio"] is None and uf.get("consensus_ratio") is not None:
                    tf["consensus_ratio"] = uf["consensus_ratio"]
                for lbl in uf.get("corroborated_by") or ():
                    if lbl not in up_corrob:
                        up_corrob.append(lbl)
                for sv, cnt in (uf.get("severity_votes") or {}).items():
                    up_votes[sv] = up_votes.get(sv, 0) + int(cnt)
                for sk in uf.get("source_steps") or ():
                    up_step_ids.add(sk.split(".", 1)[0])
                    if sk not in tf["source_steps"]:
                        tf["source_steps"].append(sk)
            replaced_dom_steps = {
                sid for sid in (tf_step_ids & dominating_steps)
                if ancestry.get(sid, set()) & up_step_ids
            }
            if replaced_dom_steps:
                kept_terminal_items = [
                    it for it in terminal_active_raw
                    if it.get("step_key") in orig_keys
                    and it.get("step_id") not in replaced_dom_steps
                    and findings_similar(tf, it)
                ]
                rebuilt = (
                    dedupe_findings(kept_terminal_items, replicated_totals=replicated_totals)
                    if kept_terminal_items else []
                )
                new_corrob = []
                new_votes = {}
                new_consensus = None
                for rf in rebuilt:
                    if new_consensus is None and rf.get("consensus_ratio") is not None:
                        new_consensus = rf["consensus_ratio"]
                    for lbl in rf.get("corroborated_by") or ():
                        if lbl not in new_corrob:
                            new_corrob.append(lbl)
                    for sv, cnt in (rf.get("severity_votes") or {}).items():
                        new_votes[sv] = new_votes.get(sv, 0) + int(cnt)
                for lbl in up_corrob:
                    if lbl not in new_corrob:
                        new_corrob.append(lbl)
                for sv, cnt in up_votes.items():
                    new_votes[sv] = new_votes.get(sv, 0) + cnt
                if new_corrob:
                    tf["corroborated_by"] = new_corrob
                if new_votes:
                    tf["severity_votes"] = new_votes
                if new_consensus is not None:
                    tf["consensus_ratio"] = new_consensus
            else:
                for lbl in up_corrob:
                    if lbl not in tf["corroborated_by"]:
                        tf["corroborated_by"].append(lbl)
                for sv, cnt in up_votes.items():
                    tf["severity_votes"][sv] = tf["severity_votes"].get(sv, 0) + cnt

    has_disprove = bool(critic_step_ids)
    disprove_removed = len(disproved_deduped)
    disprove_candidates = 0
    if has_disprove:
        critic_ancestors = set()
        for cid in critic_step_ids:
            critic_ancestors.update(ancestry.get(cid, ()))
        upstream_of_critics_raw = [it for sid in critic_ancestors for it in per_step_active.get(sid, ())]
        upstream_cnt = len(dedupe_findings(upstream_of_critics_raw, replicated_totals=replicated_totals)) if upstream_of_critics_raw else 0
        terminal_critics = {
            cid for cid in critic_step_ids
            if not any(cid in ancestry.get(other, ()) for other in critic_step_ids)
        }
        critic_active_raw = [it for cid in terminal_critics for it in per_step_active.get(cid, ())]
        critic_survived = len(dedupe_findings(critic_active_raw, replicated_totals=replicated_totals)) if critic_active_raw else 0
        critic_descendants = {sid for sid, anc in ancestry.items() if anc & critic_step_ids}
        uncritiqued_emitting = done_emitting - (critic_step_ids | critic_ancestors | critic_descendants)
        adjudicated_terminal = []
        for tf in terminal_deduped:
            tf_steps = {sk.split(".", 1)[0] for sk in (tf.get("source_steps") or ()) if sk}
            if tf.get("step_id"):
                tf_steps.add(tf["step_id"])
            if (tf_steps & (critic_step_ids | critic_ancestors)) or (
                (tf_steps & critic_descendants) and not (tf_steps & uncritiqued_emitting)
            ):
                adjudicated_terminal.append(tf)
        survived_cnt = max(critic_survived, len(adjudicated_terminal))
        disprove_candidates = max(upstream_cnt, survived_cnt + disprove_removed)

    combined = terminal_deduped + disproved_deduped
    combined.sort(key=lambda x: (
        1 if x["status"] == "disproved" else 0,
        SEVERITY_RANK.get(x["severity"], 9),
        x["file"],
        x["line"] if x["line"] is not None else 10**9,
        x["finding_id"],
    ))
    return combined, {
        "has_disprove": has_disprove,
        "candidates": disprove_candidates,
        "disproved": disprove_removed,
        "has_final_step": bool(dominating_steps or critic_step_ids),
        "has_emitting_step": bool(done_emitting),
    }


def _lookup_dotted_field(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _is_finding_dict(item):
    return isinstance(item, dict) and ("file" in item or "title" in item)


def _step_finding_contract(spec):
    """Return `(active_paths, can_disprove, declares_disproved)` for a step specification."""
    if not isinstance(spec, dict):
        return ("findings",), True, False
    stype = spec.get("type")
    if stype is not None and stype not in ("instruction", "skill", "command", "storage"):
        return (), False, False
    out_data = (spec.get("outputs") or {}).get("data")
    has_out_schema = isinstance(out_data, dict) and bool(out_data)
    f_spec = out_data.get("findings") if has_out_schema else None
    d_spec = out_data.get("disproved") if has_out_schema else None
    findings_is_list = isinstance(f_spec, dict) and f_spec.get("type") == "list"
    disproved_is_list = isinstance(d_spec, dict) and d_spec.get("type") == "list"
    disproved_non_list = isinstance(d_spec, dict) and d_spec.get("type") != "list"

    grounded_paths = []
    for chk in spec.get("checks") or ():
        if isinstance(chk, dict) and chk.get("kind") == "findings_grounded":
            p = chk.get("path") or "findings"
            if p not in grounded_paths:
                grounded_paths.append(p)

    if grounded_paths:
        active = []
        if "findings" in grounded_paths or findings_is_list or not has_out_schema:
            active.append("findings")
        for p in grounded_paths:
            if p != "disproved" and p not in active:
                active.append(p)
        can_disp = ("disproved" in grounded_paths) or not disproved_non_list
        return tuple(active), can_disp, disproved_is_list

    if has_out_schema:
        if not findings_is_list and not disproved_is_list:
            return (), False, False
        active = ("findings",) if findings_is_list else ()
        can_disp = disproved_is_list or (findings_is_list and not disproved_non_list)
        return active, can_disp, disproved_is_list

    return ("findings",), True, False


def grounded_check_paths(step_spec, data):
    """Return ordered `(path, required)` pairs for `findings_grounded`, including implicit `findings`/`disproved` guards."""
    checks = step_spec.get("checks") or ()
    out_data = ((step_spec.get("outputs") or {}).get("data") or {})
    pairs = []
    seen = set()
    for chk in checks:
        if chk.get("kind") != "findings_grounded":
            continue
        path = chk.get("path") or "findings"
        if path in seen:
            continue
        seen.add(path)
        field_spec = out_data.get(path) if isinstance(out_data, dict) else None
        req = bool(field_spec.get("required", True)) if isinstance(field_spec, dict) else True
        pairs.append((path, req))
    if pairs and isinstance(data, dict):
        active_paths, can_disprove, _ = _step_finding_contract(step_spec)
        if "findings" in active_paths and "findings" not in seen and "findings" in data:
            pairs.append(("findings", False))
        if can_disprove and "disproved" not in seen and "disproved" in data:
            pairs.append(("disproved", False))
    return pairs


def preflight_findings_grounded_io(step_spec, data, project_path, *, rev=None, cache=None):
    """Run all `findings_grounded` filesystem/Git checks outside SQLite transactions."""
    results = dict(cache or {})
    for path, req in grounded_check_paths(step_spec, data):
        if path in results:
            continue
        found, val = _lookup_dotted_field(data, path)
        if not found or (val is None and not req):
            results[path] = [] if not req else [f"check findings_grounded failed: missing data.{path}"]
        else:
            results[path] = verify_findings_grounded_io(val, project_path, path_label=path, rev=rev)
    return results


def evaluate_findings_grounded_checks(step_spec, data, project_path, *, rev=None, preflight_io=None, preflight_matches_root=False):
    """Validate `findings_grounded` checks (reusing preflight results when matching)."""
    cached = (
        preflight_io.get("findings_grounded") or {}
        if (preflight_matches_root and preflight_io.get("data") == data and preflight_io.get("findings_rev") == rev)
        else {}
    )
    reasons = []
    for path, req in grounded_check_paths(step_spec, data):
        if path in cached:
            reasons.extend(cached[path])
        else:
            found, val = _lookup_dotted_field(data, path)
            if not found or (val is None and not req):
                if req:
                    reasons.append(f"check findings_grounded failed: missing data.{path}")
            else:
                reasons.extend(verify_findings_grounded_io(val, project_path, path_label=path, rev=rev))
    return reasons


def remediated_files_by_step(defn, step_rows, *, manual_skips=()):
    """Map DAG ancestor step IDs to normalized file paths reported in completed `fixed_files` remediation steps."""
    steps_list = defn.get("steps") or () if isinstance(defn, dict) else ()
    rem_step_ids = set()
    ver_step_ids = set()
    for st in steps_list:
        if not isinstance(st, dict) or not st.get("id"):
            continue
        out_data = (st.get("outputs") or {}).get("data") or {}
        if isinstance(out_data, dict):
            if "fixed_files" in out_data:
                rem_step_ids.add(st["id"])
            ver_spec = out_data.get("verified")
            if isinstance(ver_spec, dict) and ver_spec.get("type") == "boolean":
                ver_step_ids.add(st["id"])
    if not rem_step_ids or not step_rows:
        return {}
    try:
        ancestry = scenario_format.ancestors(defn)
    except Exception:
        return {}
    tracked_ids = rem_step_ids | ver_step_ids
    rows_by_sid = {}
    for srow in step_rows:
        sid = scenario_format.row_opt(srow, "step_id")
        if sid in tracked_ids:
            rows_by_sid.setdefault(sid, []).append(srow)
    manual_set = set(manual_skips or ())
    by_ancestor = {}
    for rem_sid in rem_step_ids:
        rows = rows_by_sid.get(rem_sid) or ()
        if not rows or not all(scenario_format.row_opt(r, "status") in {"done", "skipped"} for r in rows):
            continue
        done_rows = [r for r in rows if scenario_format.row_opt(r, "status") == "done"]
        if not done_rows:
            continue
        downstream_verifiers = [vid for vid in ver_step_ids if rem_sid in ancestry.get(vid, ())]
        verified_ok = True
        for vid in downstream_verifiers:
            v_rows = rows_by_sid.get(vid) or ()
            if not v_rows:
                verified_ok = False
                break
            active_v = [
                vr for vr in v_rows
                if not (
                    scenario_format.row_opt(vr, "status") == "skipped"
                    and scenario_format.row_opt(vr, "matrix_index") is None
                    and (scenario_format.row_opt(vr, "step_key") or scenario_format.row_opt(vr, "step_id")) not in manual_set
                    and (str(scenario_format.row_opt(vr, "reason") or "").strip() == "if evaluated to false")
                )
            ]
            if not active_v:
                continue
            for vr in active_v:
                raw_vres = scenario_format.row_opt(vr, "result_json")
                if scenario_format.row_opt(vr, "status") != "done" or not raw_vres:
                    verified_ok = False
                    break
                try:
                    vp = json.loads(raw_vres)
                except (ValueError, TypeError):
                    verified_ok = False
                    break
                vdata = vp.get("data") if isinstance(vp, dict) else None
                if not isinstance(vdata, dict) or vdata.get("verified") is not True:
                    verified_ok = False
                    break
            if not verified_ok:
                break
        if not verified_ok:
            continue
        fixed_files = set()
        for r in done_rows:
            raw_res = scenario_format.row_opt(r, "result_json")
            if not raw_res:
                continue
            try:
                parsed = json.loads(raw_res)
            except (ValueError, TypeError):
                continue
            data = parsed.get("data") if isinstance(parsed, dict) else None
            if isinstance(data, dict) and data.get("tests_passed") is False:
                continue
            raw_files = data.get("fixed_files") if isinstance(data, dict) else None
            if not isinstance(raw_files, list):
                continue
            for p in raw_files:
                if isinstance(p, str):
                    nf = _normalize_file(p)
                    if nf:
                        fixed_files.add(nf)
        if not fixed_files:
            continue
        for anc_id in ancestry.get(rem_sid, ()):
            by_ancestor.setdefault(anc_id, set()).update(fixed_files)
    return {sid: frozenset(paths) for sid, paths in by_ancestor.items()}


def default_finding_resolution(finding, remediated_by_step=None):
    """Default resolution for a finding when no explicit user triage feedback overrides it."""
    if finding.get("status") == "disproved":
        return "unreviewed_dismissed"
    if remediated_by_step:
        nf = _normalize_file(finding.get("file") or "")
        step_ids = {
            sk.split(".", 1)[0]
            for sk in (finding.get("source_steps") or ())
            if isinstance(sk, str) and sk
        }
        if not step_ids and finding.get("step_id"):
            step_ids = {finding["step_id"]}
        if nf and step_ids and all(nf in (remediated_by_step.get(sid) or ()) for sid in step_ids):
            return "fixed"
    return "open"
