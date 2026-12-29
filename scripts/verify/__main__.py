"""Verify GifAgent locally. Example: python -m scripts.verify check review editor"""
from __future__ import annotations

import argparse
import json
import sys
from importlib.util import find_spec
from pathlib import Path

from scripts.verify.features import FEATURES, targets


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode, help_text in (
        ("list", "List workflows or show one workflow's files and checks"),
        ("check", "Run core rules plus the chosen feature tests in an isolated copy"),
    ):
        child = commands.add_parser(mode, help=help_text)
        child.add_argument("areas", nargs="*", metavar="FEATURE", help=", ".join(FEATURES))
    commands.add_parser("doctor", help="Check Python modules, media tools and browser launch")
    commands.add_parser("ui", help="Drive the actual workbench on isolated fixtures")
    commands.add_parser("full", help="Run the complete offline suite, configured mypy and browser proof")
    args = parser.parse_args(argv)
    areas = list(dict.fromkeys(getattr(args, "areas", [])))
    for area in areas:
        if area not in FEATURES:
            parser.error(f"Unknown feature {area!r}. Run python -m scripts.verify list")
    if args.mode == "list":
        for key in areas or FEATURES:
            feature = FEATURES[key]
            print(f"{key:12} {feature.journey}  [{feature.entry}]")
            if areas:
                print(f"  {feature.expected}")
                for test in targets(Path(__file__).resolve().parents[2], [key]):
                    print(f"  {test}")
        return 0

    if find_spec("yaml") is None:
        print(f"BLOCKED Missing PyYAML in {sys.executable}")
        return 2
    from scripts.verify.runner import Blocked, doctor, verify
    if args.mode == "doctor":
        try:
            print(json.dumps(doctor("doctor"), ensure_ascii=False, indent=2))
        except Blocked as exc:
            print(f"BLOCKED {exc}")
            return 2
        return 0
    return verify(args.mode, areas)


if __name__ == "__main__":
    raise SystemExit(main())
