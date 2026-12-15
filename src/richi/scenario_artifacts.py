"""Artifact references and source-bound measurements in scenario reports."""

from . import artifact_format, artifact_objects, artifact_shortlinks, measurement_values, scenario_registry, templating
from .errors import ArtifactError


MAX_ARTIFACTS = 50
MAX_RECORD_SOURCES = 100
# A new memory.record always reserves two of its 100 sources for the scenario and run.
MAX_RECORDED_ARTIFACTS = MAX_RECORD_SOURCES - 2


def _parse_artifact_uri_syntax(uri, store_uuid=None):
    """Parse canonical `richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]` via artifact_objects.parse."""
    if not isinstance(uri, str) or not uri or len(uri) > 1500 or "\x00" in uri:
        raise ArtifactError("invalid_path", "Expected a non-empty richi://artifact/... URI")
    eff_store = store_uuid
    if eff_store is None:
        prefix = "richi://artifact/"
        parts = uri[len(prefix):].split("/") if uri.startswith(prefix) else [""]
        if not artifact_format.valid_uuid(parts[0]):
            raise ArtifactError("invalid_path", "Expected richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]")
        eff_store = parts[0]
    return artifact_objects.parse(uri, eff_store)


def normalize_report_artifacts(conn, report, run_row):
    """Resolve and validate artifact references in a copy shared by preflight and report acceptance."""
    items = report.get("artifacts")
    if items is None:
        return [], []
    items = list(items) if isinstance(items, list) else items
    return items, _validate_artifact_items(conn, items, run_row=run_row)


def _validate_artifact_items(conn, artifacts, *, run_row=None):
    """Read-only verification of `report.artifacts` against `artifact_objects.parse` and SQLite catalog tables."""
    if not isinstance(artifacts, list) or len(artifacts) > MAX_ARTIFACTS:
        return ["report.artifacts must be a list of at most %d richi://artifact/... URIs" % MAX_ARTIFACTS]
    if not artifacts:
        return []
    run_kind = ((run_row["run_kind"] if run_row and "run_kind" in run_row.keys() else None) or "prod")
    run_proj = run_row["project_id"] if run_row and "project_id" in run_row.keys() else None
    store_uuid = None
    has_art_tables = False
    if conn is not None:
        has_art_tables = scenario_registry.has_artifact_tables(conn)
        srow = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_store_uuid'").fetchone()
        store_uuid = srow[0] if srow and srow[0] else None

    if conn is None or not store_uuid or not artifact_format.valid_uuid(store_uuid) or (run_kind != "eval" and not has_art_tables):
        return ["report.artifacts failed: artifact store is not initialized in this workspace"]

    reasons = []
    for idx, item in enumerate(artifacts):
        if isinstance(item, str):
            uri = item
        elif isinstance(item, dict):
            if not set(item).issubset({"uri", "kind", "title"}):
                reasons.append(f"report.artifacts[{idx}] may only contain keys uri, kind, title")
                continue
            bad_opt = False
            for opt in ("kind", "title"):
                if opt in item:
                    val = item[opt]
                    if not isinstance(val, str) or len(val) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                        reasons.append(f"report.artifacts[{idx}].{opt} must be single-line text <= 200 chars")
                        bad_opt = True
            if bad_opt:
                continue
            uri = item.get("uri")
        else:
            reasons.append(f"report.artifacts[{idx}] must be a URI string or object")
            continue

        if isinstance(uri, str) and artifact_shortlinks.is_short(uri):
            try:
                uri = artifact_shortlinks.expand(conn, uri, project=run_proj if run_kind != "eval" else None)
            except ArtifactError as exc:
                reasons.append(f"report.artifacts[{idx}] invalid artifact short link ({exc.code}): {exc}")
                continue
            artifacts[idx] = uri if isinstance(item, str) else dict(item, uri=uri)

        try:
            entity_id, version_uid, rel_path = _parse_artifact_uri_syntax(uri, store_uuid=store_uuid)
        except ArtifactError as exc:
            reasons.append(f"report.artifacts[{idx}] invalid richi://artifact/ URI ({exc.code}): {exc}")
            continue

        if run_kind == "eval":
            continue

        vrow = conn.execute(
            "SELECT closed, project_id FROM artifact_versions WHERE entity_id = ? AND version_uid = ?",
            (entity_id, version_uid),
        ).fetchone()
        if vrow is None:
            reasons.append(f"report.artifacts[{idx}] unknown artifact version: {entity_id}@{version_uid}")
            continue
        if not vrow[0]:
            reasons.append(f"report.artifacts[{idx}] artifact version is not sealed (closed=1 required): {entity_id}@{version_uid}")
            continue
        if run_proj is not None and vrow[1] != run_proj:
            linked = conn.execute(
                "SELECT 1 FROM artifact_projects WHERE entity_id = ? AND project_id = ?",
                (entity_id, run_proj),
            ).fetchone()
            if linked is None:
                reasons.append(f"report.artifacts[{idx}] artifact {entity_id} is not visible in project '{run_proj}'")
                continue
        if rel_path is not None:
            frow = conn.execute(
                "SELECT 1 FROM artifact_files WHERE entity_id = ? AND version_uid = ? AND path = ?",
                (entity_id, version_uid, rel_path),
            ).fetchone()
            if frow is None:
                reasons.append(f"report.artifacts[{idx}] file '{rel_path}' not found in {entity_id}@{version_uid}")
    return reasons


def report_sources(conn, report, project, *, checked=False, require_links=False):
    """Keep a measurement with the exact artifact attached to its own report."""
    citations = {}
    for artifact in report.get("artifacts") or ():
        uri = artifact_objects.uppercase_escapes(artifact if isinstance(artifact, str) else artifact["uri"])
        source = citations.setdefault(uri, {"reference": uri, "type": "artifact"})
        if isinstance(artifact, dict) and artifact.get("title", "").strip():
            source.setdefault("label", artifact["title"])
        if "sha256" in source:
            continue
        entity, version, path = _parse_artifact_uri_syntax(uri)
        if path is not None:
            digest = conn.execute("SELECT sha256 FROM artifact_files WHERE entity_id=? AND version_uid=? AND path=?",
                                  (entity, version, path)).fetchone()
            if digest:
                source["sha256"] = digest[0]
    rows = (report.get("data") or {}).get("measurements")
    resolved = {}
    seen = set()
    for row in rows if isinstance(rows, list) else ():
        uri = None
        if isinstance(row, dict) and "artifact" in row:
            raw = row["artifact"]
            if not isinstance(raw, str):
                raise ValueError("measurement.artifact must be an attached artifact URI")
            if raw not in resolved:
                target = artifact_shortlinks.expand(conn, raw, project=project)
                resolved[raw] = artifact_objects.uppercase_escapes(target)
            uri = resolved[raw]
            if uri not in citations:
                raise ValueError("measurement.artifact must match an exact URI in report.artifacts")
            observation = {key: value for key, value in row.items() if key != "artifact"}
        else:
            if require_links:
                raise ValueError("Each measurement needs metric, value, unit, sample and an attached artifact URI")
            if not checked:
                continue  # Older reports can include free-form notes alongside linked observations.
            observation = row
        identity = (uri, measurement_values.observation_key(observation))
        if identity in seen:
            if checked:
                raise ValueError("Duplicate measurement in data.measurements for the same source")
            continue
        seen.add(identity)
        if uri is not None:
            _append_observation(citations[uri], observation)
    return list(citations.values())


def checkpoint_choice(conn, report, project, choice):
    """Reuse the checked files and observations of this measurement step only."""
    point = choice.get("point") if isinstance(choice, dict) else None
    if not isinstance(point, dict) or not report.get("artifacts"):
        return choice
    attached = report_sources(conn, report, project, checked=True)
    if "sources" not in point:
        return dict(choice, point=dict(point, sources=attached))
    if not isinstance(point["sources"], list):
        return choice
    by_uri = {s["reference"]: s for s in attached}
    sources = []
    for source in point["sources"]:
        ref = source.get("reference") if isinstance(source, dict) else None
        if isinstance(ref, str) and (ref.startswith("richi://artifact/") or artifact_shortlinks.is_token(ref)):
            uri = artifact_shortlinks.expand(conn, ref, project=project)
            citation = by_uri.get(artifact_objects.uppercase_escapes(uri))
            if citation:
                if "measurements" in source:
                    rows = source["measurements"]
                    if not isinstance(rows, list) or any(row not in citation.get("measurements", ()) for row in rows):
                        raise ArtifactError("invalid_reference", "Checkpoint measurements must come from this report's matching artifact")
                # A supplied hash or type must still pass normal checkpoint validation.
                source = {**citation, **source}
        sources.append(source)
    return dict(choice, point=dict(point, sources=sources))


def _append_observation(source, observation):
    rows = source.setdefault("measurements", [])
    if len(rows) >= measurement_values.MAX_OBSERVATIONS:
        raise ValueError("A source can have at most %d observations" % measurement_values.MAX_OBSERVATIONS)
    rows.append(observation)


def _merge_sources(previous, sources):
    def key(source):
        if source.get("type") == "artifact":
            uri = artifact_objects.uppercase_escapes(source["reference"])
            return (uri, source.get("sha256"), source.get("locator"), source.get("revision"), source.get("observed_at"))
        return source["reference"]
    by_ref = {key(source): source for source in previous}
    for source in sources:
        citation = key(source)
        stored = by_ref.get(citation)
        if stored is None:
            previous.append(source)
            by_ref[citation] = source
        elif source.get("measurements"):
            seen = {measurement_values.observation_key(row) for row in stored.get("measurements", ())}
            for row in source["measurements"]:
                identity = measurement_values.observation_key(row)
                if identity not in seen:
                    _append_observation(stored, row)
                    seen.add(identity)


def merge_entry_evidence(entry, sources, tags):
    """Keep all prior evidence and let entry_put validate the merged record atomically."""
    _merge_sources(entry["sources"], sources)
    entry["tags"] = list(dict.fromkeys(entry["tags"] + tags))


def validate_report_artifacts(conn, report, run_row):
    """Expand accepted references before the report payload is saved."""
    if report.get("artifacts") is None:
        return []
    artifacts, reasons = normalize_report_artifacts(conn, report, run_row)
    if not reasons:
        report["artifacts"] = artifacts
    return reasons


def record_sources(run):
    """Citations added by every memory.record, including appends to existing entries."""
    return [
        {"reference": "scenario:%s@v%d" % (run["scenario_id"], run["scenario_version"]),
         "type": "scenario", "label": run["scenario_id"]},
        {"reference": "scenario-run:" + run["id"], "type": "scenario-run", "label": run["id"]},
    ]


def _known_paths(expression, ctx):
    # A gate may resume on a different day, in another checkout or with a different agent.
    for path in expression.paths():
        if path.root in ("agent", "now", "project"):
            return False
        if path.root == "steps":
            record = ctx["steps"][path.parts[1]]
            terminal = ("done", "skipped", "failed")
            if record["status"] not in terminal:
                return False
            # A failed aggregate may still be waiting for other instances.
            if path.parts[2:] != ("status",) and any(item["status"] not in terminal for item in record.get("items", ())):
                return False
    return True


def _record_context(ctx, spec):
    """Project only a status that is certain if the dependent write is reached."""
    if "matrix" not in spec or spec.get("continue_on_failure"):
        return ctx
    step_id = spec["id"]
    current = ctx["steps"].get(step_id)
    if not current or current["status"] != "running":
        return ctx
    # This instance succeeded. A later failure would prevent the write.
    steps = dict(ctx["steps"])
    steps[step_id] = dict(current, status="done")
    return dict(ctx, steps=steps)


def _enabled(step, ctx):
    """Return None while a guard could still change before the write."""
    if step.get("_block_parent") and ctx["run"]["block_context"].get(step["_block_parent"]) is False:
        return False
    if not step.get("if"):
        return True
    guard = templating.parse_condition(step["if"])
    if not _known_paths(guard, ctx):
        return None
    try:
        return templating.evaluate(guard, ctx)
    except ValueError:
        return None  # The scheduler will diagnose an invalid condition when the step is ready.


def _append_target(conn, api, step, by_id, ctx, project):
    """Defer unknown targets and conditions to the actual write."""
    params = step["params"]
    if not params.get("entry_id"):
        return None
    try:
        target = templating.parse_template(params["entry_id"])
        if not _known_paths(target, ctx) or not _enabled(step, ctx):
            return None
        entry_id = templating.render(target, ctx)
        current = api.entry_record(conn, entry_id)
        if not current or any(tag.strip().lower() == "false-positive" for tag in current["tags"]):
            return None
        projects = current["project_ids"]
        if (project is None and projects) or (project is not None and project not in projects):
            return None
        if current["knowledge_state"] == "confirmed":
            # A hypothesis or skipped verification creates a separate entry.
            if params.get("knowledge_state") != "confirmed":
                return None
            verifier = params.get("verified_by")
            if verifier and (ctx["steps"][verifier]["status"] == "skipped" or not _enabled(by_id[verifier], ctx)):
                return None
        return current
    except ValueError:
        return None


def recorded_source_errors(conn, report, definition, spec, run, upstream, *, api=None, ctx=None, run_meta=None):
    """Validate before accepting the report while the author can still correct it."""
    if report["status"] != "done":
        return []
    checked = any(c["kind"] == "measurement_evidence" for c in spec.get("checks", ()))
    if checked:
        data = report.get("data") or {}
        rows = data.get("measurements")
        if not isinstance(rows, list):
            return ["measurement_evidence requires data.measurements to be a list"]
        reason = data.get("no_measurements_reason")
        if not rows and (not isinstance(reason, str) or not reason.strip()):
            return ["Explain the absence of measurements in data.no_measurements_reason"]
        if rows and reason:
            return ["Provide measurements or a no_measurements_reason, not both"]
    recorded = [step for step in definition["steps"] if step["type"] == "memory.record"
                and step["params"].get("evidence_from") == spec["id"]]
    if checked or recorded:
        project = run["project_id"]
        require_links = bool(checked and project and run["run_kind"] != "eval"
                             and scenario_registry.has_artifact_tables(conn))
        try:
            sources = report_sources(conn, report, project, checked=checked, require_links=require_links)
            if ctx is not None:
                ctx = _record_context(ctx, spec)
                recorded = [step for step in recorded if _enabled(step, ctx) is not False]
            if recorded and "matrix" in spec and run["run_kind"] != "eval":
                # The current instance is still claimed. Merge only the completed
                # siblings, using the same citation identity as the eventual write.
                attach_report_sources(conn, sources, upstream, project)
                if len(sources) > MAX_RECORDED_ARTIFACTS:
                    return ["memory.record can attach at most %d distinct artifacts across matrix reports"
                            % MAX_RECORDED_ARTIFACTS]
            meta = run_meta or {}
            if (recorded and run["run_kind"] == "prod" and api is not None and ctx is not None
                    and meta.get("case_id") is None and meta.get("memory_mode") is None):
                by_id = {step["id"]: step for step in definition["steps"]}
                for step in recorded:
                    current = _append_target(conn, api, step, by_id, ctx, project)
                    if current is None:
                        continue
                    # entry_record returns a fresh snapshot. Validate the same merge again at write time.
                    _merge_sources(current["sources"], record_sources(run) + sources)
                    if len(current["sources"]) > MAX_RECORD_SOURCES:
                        return ["memory.record can keep at most %d sources including existing evidence"
                                % MAX_RECORD_SOURCES]
        except (ValueError, ArtifactError) as exc:
            return [str(exc)]
    return []


def attach_report_sources(conn, sources, upstream, project):
    """Bind each matrix instance's measurements to the artifacts in its own report."""
    for report in upstream.get("items", [upstream]):
        if report["status"] == "done":
            _merge_sources(sources, report_sources(conn, report, project))
