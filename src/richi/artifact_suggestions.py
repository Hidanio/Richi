"""Prefix suggestions over the selected catalog versions and their manifests."""

import re
import unicodedata

from . import artifact_catalog, artifact_objects, output
from .errors import ArtifactError


def folded(value):
    # Line-break and script joining controls can occur inside a word.
    # U+200B ZERO WIDTH SPACE and visible hyphens still separate words.
    value = value.replace("\u00ad", "").replace("\u2060", "")
    value = value.replace("\u200c", "").replace("\u200d", "")
    return unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")


def ranked_rows(conn, sql, params, limit):
    # The common case uses SQLite's bounded top-N sort. An individually oversized
    # hit can leave a slot open; only then step past the first batch in the same snapshot.
    count = 0
    for row in conn.execute(sql, dict(params, fetch=limit + 1, skip=0)):
        count += 1
        yield row
    if count == limit + 1:
        yield from conn.execute(sql, dict(params, fetch=-1, skip=count))


def suggest(catalog, args):
    filters = artifact_catalog.filters_for(args, catalog.project or args.project)
    tasks = artifact_catalog.task_table(catalog.use_corrections)
    selection, params = artifact_catalog.selection_sql(filters, tasks=tasks, include_roles=False)
    prefix = folded(args.prefix).strip()
    if not prefix:
        raise ArtifactError("invalid_reference", "Enter a nonempty suggestion prefix")
    # SQLite calls rank for every candidate. Let the regex skip positions after
    # letters or digits; underscores remain word separators in filenames.
    word_start = re.compile(r"(?<![^\W_])" + re.escape(prefix))

    def rank(value):
        value = folded(value)
        if value == prefix:
            return 1
        start = value.find(prefix)
        if start < 0:
            return 0
        if start == 0:
            return 2
        while match := word_start.search(value, start):
            # A Unicode mark extends its base character, which can itself be
            # punctuation (e.g. a symbol followed by a variation selector).
            base = match.start() - 1
            while base >= 0 and unicodedata.category(value[base])[0] == "M":
                base -= 1
            if base < 0 or not value[base].isalnum():
                return 3
            # Skip the rest of this word's marks, then consider overlapping hits.
            start = match.start()
            while start < len(value) and unicodedata.category(value[start])[0] == "M":
                start += 1
            start += 1
        return 0

    conn = catalog.conn
    conn.create_function("artifact_prefix_rank", 1, rank, deterministic=True)
    conn.create_function("artifact_basename", 1, lambda path: path.rsplit("/", 1)[-1] if path else "", deterministic=True)
    # Keep the version selection from being flattened into a scan of all historical
    # manifests; SQLite can reuse it for titles, files and tags. Limit actual hits last.
    # Look up each selected entity by ID before ranking its full title or expanding
    # its tags. Early planner statistics can otherwise favor scanning all entities.
    # A left join probes each selected manifest by key. SQLite 3.40 can scan all
    # historical files to build a Bloom filter for the equivalent inner join.
    # An absent path ranks as an empty basename, so only real files can match.
    order = "label IS NULL, score, kind_order, label, uid, path"
    file_name = "coalesce(f.path, '')" if "/" in prefix else "artifact_basename(f.path)"
    # In the map, a path retained across editions should occupy just one slot.
    # With a single max() SQLite takes the UID from that same row. The edition
    # number is unique within each card, including when a task selects only old editions.
    group = "GROUP BY kind_order,entity_id,label,path" if filters["all"] else ""
    edition = "max(version)" if filters["all"] else "version"
    sql = f"""
        WITH selected AS ({selection} LIMIT -1 OFFSET 0), candidates(kind_order,label,uid,path,score,entity_id,version) AS (
            SELECT 0,s.title,s.version_uid,NULL,artifact_prefix_rank(e.title),s.entity_id,s.version
            FROM selected s CROSS JOIN entities e ON unlikely(e.id=s.entity_id)
            UNION ALL
            SELECT 1,artifact_basename(f.path),s.version_uid,f.path,
                   artifact_prefix_rank({file_name}),s.entity_id,s.version
            FROM selected s LEFT JOIN artifact_files f
                ON unlikely(f.entity_id=s.entity_id) AND unlikely(f.version_uid=s.version_uid)
            UNION ALL
            SELECT DISTINCT 2,CASE WHEN length(t.value)<=:budget THEN t.value END,NULL,NULL,
                   artifact_prefix_rank(t.value),NULL,0
            FROM selected s CROSS JOIN entities e ON unlikely(e.id=s.entity_id)
                            CROSS JOIN json_each(e.tags) t
        ), best AS (
            SELECT kind_order,label,uid,path,score,{edition} AS edition FROM candidates
            WHERE score>0 {group} ORDER BY {order} LIMIT :fetch OFFSET :skip
        )
        SELECT b.*,s.entity_id,s.version_uid,s.version,s.title,s.long_title,s.head,s.project_id,s.publication_project,
               coalesce(:task, (SELECT t.task_id FROM {tasks} t
                   WHERE unlikely(t.entity_id=s.entity_id) AND unlikely(t.version_uid=s.version_uid)
                     AND t.project_id=coalesce(:project,s.publication_project)
                     AND t.role='produced')) AS task_id
        FROM best b LEFT JOIN selected s ON s.version_uid=b.uid
        ORDER BY {order}
    """
    result = {"status": "ok", "suggestions": [], "truncated": False}
    items = result["suggestions"]
    rows = ranked_rows(conn, sql, dict(params, budget=args.max_chars), args.limit)
    for row in rows:
        if len(items) == args.limit or row["label"] is None:
            result["truncated"] = True
            break
        kind = ("title", "file", "tag")[row["kind_order"]]
        item = {"kind": kind, "label": row["label"]}
        if kind != "tag":
            item.update(artifact_id=row["entity_id"][9:], title=row["title"], version=row["version"],
                        matched_version_uri=catalog.uri(row),
                        latest_version_uri=artifact_objects.address(catalog.uid, row["entity_id"], row["head"]),
                        project_id=row["project_id"], task_id=row["task_id"])
            if row["long_title"]:
                item["title_truncated"] = True
            if row["project_id"] is not None and row["project_id"] != row["publication_project"]:
                item["external_project"] = True
        if kind == "file":
            item.update(path=row["path"], file_uri=catalog.uri(row, row["path"]))
        items.append(item)
        required = len(output.rendered(result))
        if required > args.max_chars:
            # JSON true is one character shorter than false. At that boundary
            # the hit fits exactly if another match really will be omitted.
            fits_if_truncated = not result["truncated"] and required == args.max_chars + 1
            result["truncated"] = True
            if fits_if_truncated and next(rows, None) is not None:
                break
            items.pop()
            if items and len(output.rendered(dict(result, suggestions=[item]))) <= args.max_chars:
                # This actionable hit fits alone; the previous ranked hits consumed its budget.
                break
        if len(items) == args.limit and result["truncated"]:
            break
    return result
