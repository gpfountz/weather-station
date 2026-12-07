#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Greg Pfountz
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.

"""Check (or add with --fix) the license header every source file carries."""

from __future__ import annotations

import sys
from pathlib import Path

HOLDER = "Greg Pfountz"
YEAR = "2026"

HEADER = f"""# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) {YEAR} {HOLDER}
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.
"""

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".toml", ".js", ".css", ".html"}
# Web files carry a short notice in their own comment syntax; --fix does not add it.
SHORT_NOTICE = {".js", ".css", ".html"}
NAMES = {"Dockerfile", ".env.example", ".dockerignore"}
SKIP_DIRS = {".git", "config", "data", "venv", ".venv", "__pycache__", ".pytest_cache"}


def source_files() -> list[Path]:
    found = []
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix in SUFFIXES or path.name in NAMES:
            found.append(path)
    return found


def has_header(text: str) -> bool:
    return "SPDX-License-Identifier: GPL-3.0-only" in "\n".join(text.splitlines()[:6])


def add_header(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    head = lines[:1] if lines and lines[0].startswith("#!") else []
    rest = lines[len(head):]
    path.write_text("".join(head) + HEADER + ("\n" if rest and rest[0].strip() else "") + "".join(rest), encoding="utf-8")


def main(argv: list[str]) -> int:
    missing = [p for p in source_files() if not has_header(p.read_text(encoding="utf-8"))]
    if "--fix" in argv:
        for path in (p for p in missing if p.suffix not in SHORT_NOTICE):
            add_header(path)
            print(f"added header: {path.relative_to(ROOT)}")
        return 0
    for path in missing:
        print(f"missing license header: {path.relative_to(ROOT)}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
