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
    # A more recent reading of the same size supports the same growth
    # threshold for longer. Drop duplicates before approximating by bucket.
    points = sorted({point[1]: point for point in points}.values())
    if len(points) <= MAX_POINTS:
        return points
    # A rolling window can span one extra bucket,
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


def _recent(last, cutoff, now):
    # Compact the two streams independently so frequent manual checks cannot
    # evict a scheduled measurement before its comparison window expires.
    if "notify_points" not in last:
        # Legacy histories mixed both kinds of check. Protect all their points
        # from manual compaction until new background readings take over.
        last = {"notify_points": last.get("points", ())}
    return {key: [p for p in last.get(key, ()) if cutoff <= p[0] <= now]
            for key in ("points", "notify_points")}


def _minimum(history, at):
    points = history["points"] + history["notify_points"]
    return min((p for p in points if p[0] < at), key=lambda p: (p[1], p[0]), default=None)


def _retain(last, cutoff, threshold):
    # Partial scans must expire the same history as complete scans, otherwise
    # increasing the interval can revive alerts without a new measurement.
    sample = dict(last, **_recent(last, cutoff, last["at"]))
    change = sample.get("change")
    if change and sample.get("before_at", last["at"] - change["elapsed_seconds"]) < cutoff:
        # A newer pair may still confirm the same growth episode.
        before = _minimum(sample, last["at"])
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
        same_directory = last.get("identity") == identity and last.get("at", now) <= now
        history = _recent(last if same_directory else {}, cutoff, now)
        size = row["bytes_allocated"]
        before = _minimum(history, now)
        if before:
            compared += 1
        change = None
        if before and threshold and size - before[1] >= threshold:
            change = dict(path=path, before_bytes=before[1], after_bytes=size, delta_bytes=size-before[1],
                          elapsed_seconds=max(1, round(now-before[0])), checked_at=timestamp,
                          first_seen=last.get("change", {}).get("first_seen", timestamp))
            findings.append(change)
        key = "notify_points" if notify else "points"
        history[key] = _history(history[key], now, size, window)
        sample = dict(identity=identity, at=now, **history)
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
