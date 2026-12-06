"""Reconstruct the shipped pre-correction catalog on a disposable test database."""

from richi import graph


def previous_artifact_layout(conn, version):
    if version not in (4, 6, 7):
        raise ValueError("Expected the artifact draft, schema 6 or schema 7")
    for table in ("scenario_events", "scenario_steps", "scenario_runs"):
        conn.execute("DROP TABLE IF EXISTS " + table)
    if version in (4, 6):
        conn.execute("DROP VIEW artifact_projected_links")
        conn.execute("DROP VIEW artifact_active_tasks")
        conn.execute("DROP TABLE artifact_task_events")
        conn.execute("CREATE VIEW artifact_projected_links AS " + graph.artifact_projection_sql(active=False))
    if version == 4:
        for table in ("tracker_board", "tracker_receipts", "tracker_links", "tracker_items"):
            conn.execute("DROP TABLE " + table)
    conn.execute("PRAGMA user_version=" + str(version))
