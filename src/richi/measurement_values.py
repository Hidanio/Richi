"""Canonical source measurement fields and validation for writers and readers."""

FIELDS = ("metric", "value", "unit", "sample")
MAX_OBSERVATIONS = 100


def observation_key(row):
    """Validate one observation and identify it independently of JSON field order."""
    if not isinstance(row, dict) or set(row) != set(FIELDS):
        raise ValueError("Each measurement requires metric, value, unit and sample")
    for field in FIELDS:
        text = row[field]
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise ValueError("measurement." + field + " must be a nonempty string")
    return tuple(row[field] for field in FIELDS)


def validate(rows):
    if not isinstance(rows, list) or len(rows) > MAX_OBSERVATIONS:
        raise ValueError("source.measurements must be an array of at most %d observations" % MAX_OBSERVATIONS)
    for row in rows:
        observation_key(row)
