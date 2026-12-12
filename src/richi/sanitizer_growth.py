"""Compare complete directory measurements in a rolling window for one workspace."""
from datetime import datetime
from pathlib import Path


BUCKETS = 24
MAX_POINTS = BUCKETS + 2
MAX_PATHS = 1500


def window_seconds(interval_hours):
    # systemd waits for the previous check to finish. Allow an extra hour for
    # the scan and scheduler delays, as in the original two-hour window.
    return (interval_hours + 1) * 3600


DEFAULT_WINDOW = window_seconds(1)


def _history(points, now, size, window):
    latest = [now, size]
    points.append(latest)
    if len(points) <= MAX_POINTS:
        return points
    # Compact only when full. A rolling window can span one extra bucket,
    # and the last measurement can outlive the minimum in its bucket.
    bucket = window // BUCKETS
    minima = {}
    for point in points:
        key = point[0] // bucket
        if key not in minima or point[1] <= minima[key][1]:
            minima[key] = point
    result = list(minima.values())
    if result[-1] != latest:
        result.append(latest)
    return result


def _minimum(points, notified, at):
    before = min((point for point in points if point[0] < at), key=lambda point: point[1], default=None)
    if notified and notified[0] < at and (before is None or notified[1] < before[1]):
        return notified
    return before


def _retain(last, cutoff, threshold):
    # Partial scans must expire the same history as complete scans, otherwise
    # increasing the interval can revive alerts without a new measurement.
    sample = dict(last, points=[point for point in last["points"] if point[0] >= cutoff])
    if "notify_point" in sample and sample["notify_point"][0] < cutoff:
        del sample["notify_point"]
    change = sample.get("change")
    if change and sample.get("before_at", last["at"] - change["elapsed_seconds"]) < cutoff:
        # A newer pair may still confirm the same growth episode.
        before = _minimum(sample["points"], sample.get("notify_point"), last["at"])
        if before and threshold and change["after_bytes"] - before[1] >= threshold:
            sample["before_at"] = before[0]
            sample["change"] = dict(change, before_bytes=before[1], delta_bytes=change["after_bytes"] - before[1],
                                    elapsed_seconds=max(1, round(last["at"] - before[0])))
        else:
            del sample["change"]
            sample.pop("before_at", None)
    return sample


def observe(previous, rows, timestamp, threshold, *, partial=False, scope=None, window=DEFAULT_WINDOW,
            notify=False):
    now = datetime.fromisoformat(timestamp).timestamp()
    cutoff = now - window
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
        notified = None
        if last.get("identity") == identity and last.get("at", now) <= now:
            points = [p for p in last["points"] if cutoff <= p[0] <= now]
            # Frequent manual checks can evict the previous background measurement.
            baseline = last.get("notify_point")
            if baseline and cutoff <= baseline[0] <= now:
                notified = baseline
                # Keep the old comparison point when this scan replaces notify_point.
                if notify and baseline not in points:
                    points.append(baseline)
                    points.sort(key=lambda point: point[0])
        size = row["bytes_allocated"]
        before = _minimum(points, notified, now)
        if before:
            compared += 1
        change = None
        if before and threshold and size - before[1] >= threshold:
            change = dict(path=path, before_bytes=before[1], after_bytes=size, delta_bytes=size-before[1],
                          elapsed_seconds=max(1, round(now-before[0])), checked_at=timestamp,
                          first_seen=last.get("change", {}).get("first_seen", timestamp))
            findings.append(change)
        sample = dict(identity=identity, points=_history(points, now, size, window), at=now)
        if notify or notified:
            sample["notify_point"] = [now, size] if notify else notified
        if scope == "agents" or last.get("agent_scope"):
            sample["agent_scope"] = True
        if change:
            sample["change"] = change
            sample["before_at"] = before[0]
        samples[path] = sample
    if partial or scope == "agents":
        for path, last in previous.items():
            # A complete agent scan can resolve its own missing paths. Preserve
            # measurements from the wider disk scan until that scope is checked.
            if not partial and last.get("agent_scope"):
                continue
            if path not in samples and path not in replaced and cutoff < last["at"] <= now and len(samples) < MAX_PATHS:
                samples[path] = _retain(last, cutoff, threshold)
                change = samples[path].get("change")
                if change and threshold and change["delta_bytes"] >= threshold:
                    findings.append(change)
    return samples, findings, compared


def summarize(groups, *, window=DEFAULT_WINDOW):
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
    return {"items": ordered[:20], "omitted": max(0, len(ordered)-20), "window_seconds": window}
