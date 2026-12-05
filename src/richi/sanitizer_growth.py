"""Compare complete directory measurements within one workspace and a rolling two-hour window."""
from datetime import datetime
from pathlib import Path


WINDOW = 7200
BUCKET = 300
MAX_PATHS = 1500


def observe(previous, rows, timestamp, threshold, *, partial=False, scope=None):
    now = datetime.fromisoformat(timestamp).timestamp()
    cutoff = now - WINDOW
    samples, findings = {}, []
    seen, replaced = set(), set()
    compared = 0
    for row in rows:
        path, identity = row["path"], row.get("directory_id")
        if identity and path in previous and identity != previous[path]["identity"]:
            replaced.add(path)
        if not identity or not row.get("size_complete") or path in seen:
            continue
        seen.add(path)
        if len(samples) >= MAX_PATHS:
            partial = True
            break
        last = previous.get(path, {})
        points = []
        if last.get("identity") == identity and last.get("at", now) <= now:
            points = [p for p in last["points"] if cutoff <= p[0] <= now]
        size = row["bytes_allocated"]
        before = min((p for p in points if p[0] < now), key=lambda p: p[1], default=None)
        if before:
            compared += 1
        change = None
        if before and threshold and size - before[1] >= threshold:
            change = dict(path=path, before_bytes=before[1], after_bytes=size, delta_bytes=size-before[1],
                          elapsed_seconds=max(1, round(now-before[0])), checked_at=timestamp,
                          first_seen=last.get("change", {}).get("first_seen", timestamp))
            findings.append(change)
        # One minimum per five-minute bucket bounds history even if the user checks repeatedly.
        if points and int(points[-1][0] // BUCKET) == int(now // BUCKET):
            if points[-1][1] > size:
                points[-1] = [now, size]
        else:
            points.append([now, size])
        sample = dict(identity=identity, points=points, at=now)
        if scope == "agents" or last.get("agent_scope"):
            sample["agent_scope"] = True
        if change:
            sample["change"] = change
        samples[path] = sample
    if partial or scope == "agents":
        for path, last in previous.items():
            # A complete agent scan can resolve its own missing paths. Preserve
            # measurements from the wider disk scan until that scope is checked.
            if not partial and last.get("agent_scope"):
                continue
            if path not in samples and path not in replaced and cutoff < last["at"] <= now and len(samples) < MAX_PATHS:
                samples[path] = last
                if last.get("change") and threshold and last["change"]["delta_bytes"] >= threshold:
                    findings.append(last["change"])
    return samples, findings, compared


def summarize(groups):
    by_path = {}
    for group in groups:
        for row in group:
            by_path[row["path"]] = row
    # When a child explains all of its parent's growth, point at the more useful child.
    redundant = set()
    for path, row in by_path.items():
        for parent in Path(path).parents:
            other = by_path.get(str(parent))
            if other and all(other[key] == row[key] for key in ("delta_bytes", "elapsed_seconds", "checked_at")):
                redundant.add(str(parent))
    ordered = sorted((row for path, row in by_path.items() if path not in redundant),
                     key=lambda row: (-row["delta_bytes"], row["path"]))
    return {"items": ordered[:20], "omitted": max(0, len(ordered)-20), "window_seconds": WINDOW}
