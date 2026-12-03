"""Compare selected cells in two Markdown pipe tables by their row keys."""

import argparse
from pathlib import Path
import re
import sys


ALIGNMENT = re.compile(r":?-+:?")


def cells(line):
    line = line.strip()
    if "|" not in line or r"\|" in line:
        raise ValueError("expected a single plain pipe table without escaped pipes")
    return [cell.strip() for cell in line.removeprefix("|").removesuffix("|").split("|")]


def read_table(path, keys, values):
    try:
        lines = path.read_text(encoding="utf-8-sig").strip().splitlines()
        if len(lines) < 3:
            raise ValueError("expected a header, separator and at least one data row")
        header, separator = map(cells, lines[:2])
        if len(header) != len(separator) or not all(ALIGNMENT.fullmatch(cell) for cell in separator):
            raise ValueError("invalid Markdown header separator")
        if len(set(header)) != len(header) or not all(header):
            raise ValueError("column names must be nonempty and unique")
        missing = [name for name in keys + values if name not in header]
        if missing:
            raise ValueError("missing column(s): " + ", ".join(missing))
        rows = {}
        for number, line in enumerate(lines[2:], start=3):
            fields = cells(line)
            if all(ALIGNMENT.fullmatch(cell) for cell in fields):
                raise ValueError(f"line {number}: expected one table per file")
            if len(fields) != len(header):
                raise ValueError(f"line {number}: expected {len(header)} cells, found {len(fields)}")
            row = dict(zip(header, fields))
            key = tuple(row[name] for name in keys)
            if not all(key) or key in rows:
                raise ValueError(f"line {number}: empty or repeated row key {key!r}; check the key columns")
            rows[key] = tuple(row[name] for name in values)
        return rows
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


def differences(source, edited, keys, values):
    for key in sorted(source.keys() | edited.keys()):
        label = ", ".join(f"{name}={value!r}" for name, value in zip(keys, key))
        if key not in source or key not in edited:
            action, row = ("removed", source[key]) if key in source else ("added", edited[key])
            details = ", ".join(f"{name}={value!r}" for name, value in zip(values, row))
            yield f"{label}: row {action} ({details})"
        else:
            for name, before, after in zip(values, source[key], edited[key]):
                if before != after:
                    yield f"{label}, {name}: {before!r} -> {after!r}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="UTF-8 file containing one original table")
    parser.add_argument("edited", type=Path, help="UTF-8 file containing one revised table")
    parser.add_argument("--key", action="append", required=True, help="row identifier column (repeatable)")
    parser.add_argument("--value", action="append", required=True, help="column to compare (repeatable)")
    args = parser.parse_args()
    columns = args.key + args.value
    if len(set(columns)) != len(columns):
        parser.error("each column must be named once, as either a key or a value")
    try:
        source = read_table(args.source, args.key, args.value)
        edited = read_table(args.edited, args.key, args.value)
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    changes = list(differences(source, edited, args.key, args.value))
    for change in changes:
        print(change)
    if changes:
        return 1
    print(f"Matched {len(source)} rows across {len(args.value)} selected value column(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
