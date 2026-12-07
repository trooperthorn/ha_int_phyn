#!/usr/bin/env python3
"""Print the manifest.json requirement for one package.

CI installs the library version the integration ships from this, so the
tests never run against a different pin than manifest.json declares.

Usage:
    pip install "$(python scripts/manifest_requirement.py aiophyn)"
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MANIFEST_PATH = (
    Path(__file__).resolve().parent.parent / "custom_components" / "phyn" / "manifest.json"
)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    package = sys.argv[1].lower()
    requirements = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["requirements"]
    for requirement in requirements:
        name = re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0]
        if name.lower() == package:
            print(requirement)
            return 0
    print(f"{package} is not in {MANIFEST_PATH.name} requirements", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
