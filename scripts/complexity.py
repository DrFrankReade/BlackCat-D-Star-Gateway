"""Rank functions by CRAP using Radon and coverage.py's per-function JSON report.

Run from the repository root against coverage JSON from the same checkout.
See ARCHITECTURE.md for the gateway test commands.
"""

import argparse
import json
from pathlib import Path

from radon.complexity import cc_visit


def functions(blocks, prefix=""):
    for block in blocks:
        name = prefix + block.name
        if hasattr(block, "methods"):
            yield from functions(block.methods, name + ".")
        elif not block.is_method or prefix:
            yield name, block.complexity
            yield from functions(block.closures, name + ".")


def scores(report):
    for filename, data in report["files"].items():
        path = Path(filename)
        if path.name.startswith("test_") or not path.exists():
            continue
        for name, complexity in functions(cc_visit(path.read_text(encoding="utf-8"))):
            coverage = data["functions"][name]["summary"]
            total = coverage["num_statements"]
            fraction = coverage["covered_lines"] / total if total else 1
            score = complexity + complexity**2 * (1 - fraction) ** 3
            yield score, complexity, fraction, f"{filename}:{name}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    rows = sorted(scores(json.loads(args.report.read_text())), reverse=True)
    print(" CRAP   CC   Lines   Function")
    for score, complexity, fraction, name in rows[: args.limit]:
        print(f"{score:5.1f} {complexity:4} {fraction:7.1%}   {name}")
