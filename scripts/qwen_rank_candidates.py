"""Prepare the fixed 48-point candidate pools for a private ranking batch."""
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from app.config import get
from app.pipeline.config import extract_config
from app.quality_lab.lighthouse_engine import _duration, _rank_windows, _score_locations


def save(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    temp.replace(path)


def main(batch):
    config = batch / "scoring.json"
    if not config.exists():
        save(config, {"adaptive": get("adaptive", {}), "vlm": get("vlm", {})})
    snapshot = json.loads(config.read_text(encoding="utf8"))
    cfg = extract_config(snapshot)
    cfg["vlm_keep_alive"] = "30s"
    for idx, name in enumerate(json.loads((batch / "sample.json").read_text())["paths"]):
        source = Path(name)
        folder = batch / str(idx)
        folder.mkdir(exist_ok=True)
        stamp = [source.stat().st_size, source.stat().st_mtime_ns]
        if (folder / "source.json").exists():
            if json.loads((folder / "source.json").read_text(encoding="utf8")) != [name, stamp]:
                raise ValueError("sampled source changed")
        else:
            save(folder / "source.json", [name, stamp])
        if (folder / "windows.json").exists():
            continue
        duration = _duration(source)
        times = [duration * (i + 0.5) / 48 for i in range(48)]
        print(f"video {idx+1}: scoring 48 locations", flush=True)
        scored = {}
        with TemporaryDirectory(dir=folder) as tmp:
            for i in range(0, len(times), 8):
                cache = folder / f"scored-{i}.json"
                if not cache.exists():
                    save(cache, _score_locations(source, times[i:i+8], Path(tmp), cfg, snapshot))
                scored.update({float(k): v for k, v in json.loads(cache.read_text(encoding="utf8")).items()})
            # Share one time-aligned, low-resolution guard scan across both arms.
            proxy = Path(tmp) / "guard.mkv"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", name,
                            "-map", "0:v:0", "-an", "-vf", "fps=8,scale=320:-2:flags=area",
                            "-c:v", "ffv1", str(proxy)], check=True)
            wins = _rank_windows(proxy, times, scored, duration, cfg, export_base=True)
        save(folder / "windows.json", {"times": times, "windows": wins})
        print(f"video {idx+1}: saved {len(wins)} windows", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
