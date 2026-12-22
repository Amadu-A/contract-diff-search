"""Offline acceptance check. No application imports, alignment or transformation of results."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def key(cell):
    if cell is None:
        return None
    return (cell["address"], cell["type"], cell["value"])


def events(sheet):
    out = Counter()
    seen = {"old": set(), "new": set()}
    for event in sheet["differences"]:
        left, right = key(event["old"]), key(event["new"])
        require(left or right, "Empty event")
        kind = "added" if left is None else "removed" if right is None else "changed"
        require(kind == event["kind"], f"Wrong kind in {sheet['name']}")
        for side, cell in (("old", left), ("new", right)):
            if cell:
                require(cell[0] not in seen[side], f"Duplicate {sheet['name']} {side} {cell[0]}")
                seen[side].add(cell[0])
        out[(kind, left, right)] += 1
    return out


def evaluate(gold, actual):
    expected = {s["name"]: s for s in gold["sheets"]}
    received = {s["name"]: s for s in actual["sheets"]}
    require(len(received) == len(actual["sheets"]), "Duplicated sheet")
    require(expected.keys() == received.keys(), f"Sheet mismatch: {expected.keys() ^ received.keys()}")
    total = Counter()
    for name, sheet in expected.items():
        ref = events(sheet)
        got = events(received[name])
        if ref != got:
            for label, delta in (("missing", ref - got), ("extra", got - ref)):
                for kind, old, new in list(delta)[:5]:
                    print(name, label, kind, old and old[0], new and new[0])
            raise ValueError(f"{name}: missing={sum((ref-got).values())}, extra={sum((got-ref).values())}")
        total.update(item[0] for item in got)
    require(total == Counter(gold["summary"]["counts"]), "Incorrect matrix totals")
    return dict(total)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("actual", type=Path, help="Independent test projection from the application")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    gold = read(args.root / "examples/excel/expected_matrix.json")
    for item in gold["inputs"].values():
        with (args.root / item["path"]).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(item["sha256"] == digest, f"Different workbook: {item['path']}")
    print("OK", evaluate(gold, read(args.actual)))


if __name__ == "__main__":
    main()
