#!/usr/bin/env python3
"""Verify requirements.lock pins satisfy pyproject direct deps (ISS-051).

Checks core + dev-extra dependencies (what CI installs). eval/serve extras
are intentionally not locked yet. Exit 1 with a readable report on drift.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = []
    for piece in version.split("."):
        digits = re.match(r"\d+", piece)
        parts.append(int(digits.group()) if digits else 0)
    return tuple(parts)


def _satisfies(version: str, spec: str) -> bool:
    v = _version_tuple(version)
    for clause in spec.split(","):
        clause = clause.strip()
        if not clause:
            continue
        match = re.match(r"(==|>=|<=|>|<|~=)\s*(.+)", clause)
        if not match:
            return False
        op, target = match.group(1), _version_tuple(match.group(2).strip())
        width = max(len(v), len(target))
        vv = v + (0,) * (width - len(v))
        tt = target + (0,) * (width - len(target))
        if op == "==" and vv != tt:
            return False
        if op == ">=" and vv < tt:
            return False
        if op == "<=" and vv > tt:
            return False
        if op == ">" and vv <= tt:
            return False
        if op == "<" and vv >= tt:
            return False
        if op == "~=" and not (vv >= tt and vv[: len(target) - 1] == tt[: len(target) - 1]):
            return False
    return True


def _parse_requirement(req: str) -> tuple[str, str]:
    match = re.match(r"([A-Za-z0-9_.-]+)\s*(.*)", req)
    assert match is not None
    return _norm(match.group(1)), match.group(2).strip()


def check(root: Path) -> list[str]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    direct: list[str] = list(project.get("dependencies", []))
    direct += list(project.get("optional-dependencies", {}).get("dev", []))

    locked: dict[str, str] = {}
    for raw in (root / "requirements.lock").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, _, version = line.split(";", 1)[0].partition("==")
        if version:
            locked[_norm(name.strip())] = version.strip()

    problems: list[str] = []
    for req in direct:
        name, spec = _parse_requirement(req)
        pinned = locked.get(name)
        if pinned is None:
            problems.append(f"{req}: not pinned in requirements.lock")
        elif spec and not _satisfies(pinned, spec):
            problems.append(f"{req}: lock pins {pinned}, which does not satisfy '{spec}'")
    return problems


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    problems = check(root)
    if problems:
        print("requirements.lock drift detected:")
        for problem in problems:
            print(f"  - {problem}")
        print("Regenerate the lock (see header of requirements.lock).")
        raise SystemExit(1)
    print("requirements.lock satisfies all core+dev direct dependencies.")


if __name__ == "__main__":
    main()
