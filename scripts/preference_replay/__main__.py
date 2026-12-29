"""Run a deterministic, explicitly scoped review replay with no runtime side effects."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

if __name__ == "__main__":
    # Set before importing NumPy. Do not change thread policy for callers importing this module.
    for name in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[name] = "1"

from .data import PINS, demo, load, require
from .metrics import movements, summary, withdrawals
from .replay import evaluate
from .report import render


BASELINE = "2c14307650ede9b7f0f4fadbf184af0d2e66b3ea"


def _code_digest() -> str:
    """Identify the scoring code in use independently of the historical data and baseline commit."""
    package = Path(__file__).resolve().parent
    root = package.parents[1]
    services = root / "app/services"
    paths = [*package.glob("*.py"), *[services / n for n in (
        "agent_memory/__init__.py", "agent_memory/library.py", "agent_memory/motion_cache.py",
        "agent_memory/ranking.py", "review_vectors.py", "scoring_events.py", "preference_types.py",
        "vector_math.py", "candidate_vectors.py",
    )]]
    code = sha256()
    for path in sorted(paths):
        code.update(path.relative_to(root).as_posix().encode() + b"\0")
        code.update(sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    return code.hexdigest()


def _json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")) +
            "\n").encode()


def run(study: Path | None, output: Path, *, check: bool, quiet: bool = False) -> None:
    require(not output.is_symlink(), "Output cannot be a link")
    require(output.is_dir() if check else not output.exists(),
            "Use a new output directory, or --check for a completed run")
    if study is not None:
        require(not output.resolve().is_relative_to(study.resolve()), "Output must be outside the snapshot")
    code = _code_digest()
    clips = demo() if study is None else load(study)

    def report(current: int, total: int) -> None:
        if not quiet and (current % 10 == 0 or current == total):
            print(f"Replayed {current}/{total} films including donor withdrawals", flush=True)

    rows, refits = evaluate(clips, report)
    metrics, changes, tests = summary(rows), movements(rows), withdrawals(rows, refits)
    artifacts = {
        "orders.json": _json(rows), "refits.json": _json(refits), "summary.json": _json(metrics),
        "movements.json": _json(changes), "withdrawals.json": _json(tests),
        "report.md": render(metrics, changes, tests, demo=study is None).encode(),
    }
    require(code == _code_digest(), "Implementation changed during replay")
    artifacts["manifest.json"] = _json(dict(
        schema=1, comparison_baseline=BASELINE, implementation_sha256=code,
        dataset="demo" if study is None else "optimization-1930", inputs={} if study is None else PINS,
        outputs_sha256={key: sha256(value).hexdigest() for key, value in artifacts.items()},
    ))
    if check:
        for name, value in artifacts.items():
            target = output / name
            require(not target.is_symlink() and target.is_file() and target.read_bytes() == value,
                    "Replay disagrees with " + name)
    else:
        output.mkdir(parents=True, exist_ok=False)
        for name, value in artifacts.items():  # Manifest last. Partial results cannot pass --check.
            with (output / name).open("xb") as out:
                out.write(value)
    if not quiet:
        print("Verified" if check else "Written", len(artifacts), "files", sha256(artifacts["manifest.json"]).hexdigest())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="Use an entirely synthetic fixture")
    source.add_argument("--study", type=Path, help="Explicit pinned optimization snapshot directory")
    parser.add_argument("--output", type=Path, required=True, help="New local evidence directory")
    parser.add_argument("--check", action="store_true", help="Recompute and compare existing evidence without writing")
    args = parser.parse_args()
    try:
        run(args.study, args.output, check=args.check)
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    except OSError as exc:
        parser.error("Evidence file operation failed: " + type(exc).__name__)


if __name__ == "__main__":
    main()
