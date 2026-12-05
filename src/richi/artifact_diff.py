"""Compare sealed manifests and their outgoing file dependencies using catalog metadata."""

from operator import itemgetter
import re

from . import output
from .artifact_format import digest
from .errors import ArtifactError


file_key = itemgetter("path")
use_key = itemgetter("src_path", "entity_id", "version_uid", "path")


def paired(before, after, key):
    """Merge two ordered streams with unique keys, retaining one row per side."""
    old, new = next(before, None), next(after, None)
    while old is not None or new is not None:
        if new is None or (old is not None and key(old) < key(new)):
            yield old, None
            old = next(before, None)
        elif old is None or key(new) < key(old):
            yield None, new
            new = next(after, None)
        else:
            yield old, new
            old, new = next(before, None), next(after, None)


def file_changes(catalog, before, after, lower):
    manifests = (catalog.file_descriptors(version, lower) for version in (before, after))
    for old, new in paired(*manifests, key=file_key):
        if old is not None and new is not None and old["sha256"] == new["sha256"]:
            continue
        row = new if new is not None else old
        change = {"path": row["path"]}
        for side, file in (("before", old), ("after", new)):
            if file is not None:
                change[side] = {"sha256": file["sha256"], "size_bytes": file["size_bytes"]}
        change["change"] = "added" if old is None else "removed" if new is None else "changed"
        yield "files", row["file_id"], file_key(row), change


def outgoing(conn, version, lower):
    # Include the constant relation in the range so the whole primary key is seekable,
    # even when hundreds of different targets belong to the same source path.
    order = "l.src_path,l.relation,l.dst_id,l.dst_version_uid,l.dst_path"
    source, entity, uid, path = use_key(lower) if lower is not None else ("", "", "", "")
    return conn.execute(f"""
        SELECT l.rowid AS link_id,l.src_path,l.dst_id AS entity_id,l.dst_version_uid AS version_uid,
               l.dst_path AS path,f.sha256
        FROM artifact_file_links l CROSS JOIN artifact_files f
          ON (f.entity_id,f.version_uid,f.path)=(l.dst_id,l.dst_version_uid,l.dst_path)
        WHERE l.src_id=? AND l.src_version_uid=? AND ({order})>(?,?,?,?,?)
        ORDER BY {order}""", (version["entity_id"], version["version_uid"], source, "uses", entity, uid, path))


def use_changes(catalog, before, after, lower):
    streams = (outgoing(catalog.conn, version, lower) for version in (before, after))
    for old, new in paired(*streams, key=use_key):
        if old is not None and new is not None:
            continue
        row = new if new is not None else old
        change = catalog.relation_descriptor(row, "outgoing")
        change.update(change="added" if new is not None else "removed", source_path=row["src_path"])
        yield "uses", row["link_id"], use_key(row), change


def continuation(scope, section, row_id, sort_key):
    key = section[0] + str(row_id)
    return key + "." + digest([scope, key, sort_key])


def resume(conn, token, scope, before, after):
    if token is None:
        return "files", None
    invalid = ArtifactError("invalid_cursor", "Cursor does not match this artifact comparison")
    match = re.fullmatch(r"([fu])([1-9][0-9]{0,18})\.[0-9a-f]{64}", token)
    if not match:
        raise invalid
    kind, row_id = match.groups()
    if kind == "f":
        section, sort_key = "files", file_key
        sql = "SELECT path FROM artifact_files WHERE rowid=? AND entity_id=? AND version_uid IN (?,?)"
    else:
        section, sort_key = "uses", use_key
        sql = """SELECT src_path,dst_id AS entity_id,dst_version_uid AS version_uid,dst_path AS path
                 FROM artifact_file_links WHERE rowid=? AND src_id=? AND src_version_uid IN (?,?)"""
    row = conn.execute(sql, (row_id, before["entity_id"], before["version_uid"], after["version_uid"])).fetchone()
    if row is None or token != continuation(scope, section, row_id, sort_key(row)):
        raise invalid
    return section, row


def changes(catalog, before, after, section, lower):
    if before["version_uid"] == after["version_uid"]:
        return
    if section == "files":
        yield from file_changes(catalog, before, after, lower)
        lower = None
    yield from use_changes(catalog, before, after, lower)


def compare(catalog, args):
    before, _ = catalog.lookup(args.before, version_only=True)
    after, _ = catalog.lookup(args.after_version, version_only=True)
    if before["entity_id"] != after["entity_id"]:
        raise ArtifactError("invalid_reference", "Both version URIs must belong to the same artifact")
    scope = digest(["diff", catalog.uid, catalog.generation, catalog.project, before["entity_id"],
                    before["version_uid"], after["version_uid"]])
    section, lower = resume(catalog.conn, args.after, scope, before, after)
    rows = changes(catalog, before, after, section, lower)
    result = dict(status="ok", before_uri=catalog.uri(before), after_uri=catalog.uri(after),
                  files=[], uses=[], has_more=False, next_after=None)
    current = next(rows, None)
    for index in range(args.limit):
        if current is None:
            break
        section, row_id, sort_key, change = current
        previous = result["next_after"]
        current = next(rows, None)
        result[section].append(change)
        result["has_more"] = current is not None
        result["next_after"] = continuation(scope, section, row_id, sort_key) if current is not None else None
        required = len(output.rendered(result))
        if required > args.max_chars:
            if not index:
                raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=required)
            result[section].pop()
            result.update(has_more=True, next_after=previous)
            break
    return catalog.bounded(result, args)
