"""Project membership of graph entities shared by retrieval and task evidence checks."""

from datetime import datetime, timezone
import json

from . import freshness


def project_scope_sql(reference, entry_states="'confirmed'"):
    """The single definition of a tool's project scope.

    Both arguments are SQL fragments built by our callers, never user text:
    `reference` yields the tool node ref and `entry_states` lists the accepted
    usage-entry states as literals or placeholders. Bound placeholders follow
    the two references in statement order. The catalog and recall pass the
    selected states; strict filters keep confirmed usage only.
    """
    return """
        SELECT substr(t_scope.to_ref, 9) AS id
        FROM graph_edges t_scope JOIN projects t_project
            ON t_project.id = substr(t_scope.to_ref, 9) AND substr(t_scope.to_ref, 1, 8) = 'project:'
        WHERE t_scope.from_ref = """ + reference + """
            AND t_scope.kind = 'used_in' AND t_scope.knowledge_state = 'confirmed'
            AND json_array_length(t_scope.sources) > 0
        UNION
        SELECT t_membership.project_id AS id
        FROM graph_edges t_usage
            JOIN entries t_entry ON t_entry.id = substr(t_usage.from_ref, 7)
                AND substr(t_usage.from_ref, 1, 6) = 'entry:'
            JOIN entry_projects t_membership ON t_membership.entry_id = t_entry.id
        WHERE t_usage.to_ref = """ + reference + """
            AND t_usage.kind = 'uses_tool' AND t_usage.knowledge_state = 'confirmed'
            AND json_array_length(t_usage.sources) > 0
            AND t_entry.knowledge_state IN (""" + entry_states + """)
    """


def _ts_utc(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _row_within_as_of(created_at, updated_at, max_edge_dt):
    if max_edge_dt is None:
        return True
    cdt = _ts_utc(created_at)
    udt = _ts_utc(updated_at)
    return cdt is not None and udt is not None and cdt <= max_edge_dt and udt <= max_edge_dt


def tool_projects(conn, node_ref, states=("confirmed",), max_edge_dt=None):
    states = list(states)
    if max_edge_dt is None:
        sql = project_scope_sql("?", ",".join("?" for _ in states))
        return sorted(row[0] for row in conn.execute(sql, [node_ref, node_ref, *states]))
    found = set()
    for pid, c_at, u_at in conn.execute("""
        SELECT substr(t_scope.to_ref, 9) AS id, t_scope.created_at, t_scope.updated_at
        FROM graph_edges t_scope JOIN projects t_project
            ON t_project.id = substr(t_scope.to_ref, 9) AND substr(t_scope.to_ref, 1, 8) = 'project:'
        WHERE t_scope.from_ref = ?
            AND t_scope.kind = 'used_in' AND t_scope.knowledge_state = 'confirmed'
            AND json_array_length(t_scope.sources) > 0
    """, (node_ref,)):
        if _row_within_as_of(c_at, u_at, max_edge_dt):
            found.add(pid)
    marks = ",".join("?" for _ in states)
    for pid, ec_at, eu_at, nc_at, nu_at in conn.execute("""
        SELECT t_membership.project_id AS id, t_usage.created_at, t_usage.updated_at,
               t_entry.created_at, t_entry.updated_at
        FROM graph_edges t_usage
            JOIN entries t_entry ON t_entry.id = substr(t_usage.from_ref, 7)
                AND substr(t_usage.from_ref, 1, 6) = 'entry:'
            JOIN entry_projects t_membership ON t_membership.entry_id = t_entry.id
        WHERE t_usage.to_ref = ?
            AND t_usage.kind = 'uses_tool' AND t_usage.knowledge_state = 'confirmed'
            AND json_array_length(t_usage.sources) > 0
            AND t_entry.knowledge_state IN (""" + marks + """)
    """, [node_ref, *states]):
        if _row_within_as_of(ec_at, eu_at, max_edge_dt) and _row_within_as_of(nc_at, nu_at, max_edge_dt):
            found.add(pid)
    return sorted(found)


def concept_projects(conn, node_ref, max_edge_dt=None):
    """Only a sourced, confirmed outgoing used_in edge defines concept scope."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='graph_edges'").fetchone():
        return []
    rows = conn.execute("""
        SELECT p.id, e.sources, e.created_at, e.updated_at FROM graph_edges e
            JOIN projects p ON e.to_ref = 'project:' || p.id
        WHERE e.from_ref = ? AND e.kind = 'used_in'
            AND e.knowledge_state = 'confirmed'
        ORDER BY p.id
    """, (node_ref,))
    return sorted({row[0] for row in rows if json.loads(row[1]) and _row_within_as_of(row[2], row[3], max_edge_dt)})


def entity_projects(conn, node_ref, kind, states, max_edge_dt=None):
    if kind == "artifact":
        return freshness.freshness_project_ids(conn, node_ref, {"kind": kind}, max_edge_dt=max_edge_dt)
    if kind == "concept":
        return concept_projects(conn, node_ref, max_edge_dt=max_edge_dt)
    if kind == "tool":
        return tool_projects(conn, node_ref, states, max_edge_dt=max_edge_dt)
    return []
