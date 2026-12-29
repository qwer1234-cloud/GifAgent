"""Run only with the staged EXE and synthetic, isolated runtime files."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import httpx
from PIL import Image
import uvicorn

assert getattr(sys, "frozen", False)
root = Path(os.environ["RELEASE_SMOKE_ROOT"]).resolve()
expected = root
os.chdir(root)
assert not os.path.isjunction(root / "data/exports")

from app import config
config.load_config()
from app import db
assert Path(db.DB_PATH).resolve().is_relative_to(root)
db.init_db(apply_preference=True)

folder = root / "data/exports/adaptive_test/synthetic-video"
folder.mkdir(parents=True, exist_ok=True)
for i in range(125):
    suffix = "webp" if i % 2 == 0 else "gif"
    path = folder / f"synthetic-video@@@{i+1:03d}_{i*10000}ms-{i*10000+5000}ms.{suffix}"
    Image.new("RGB", (32, 24), (i % 255, 100, 150)).save(path)

def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

from app.main import app as api_app
port = free_port()
base = f"http://127.0.0.1:{port}"
server = uvicorn.Server(uvicorn.Config(api_app, host="127.0.0.1", port=port, log_level="warning"))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
ui = None
try:
    for _ in range(150):
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError("API thread exited")
        time.sleep(0.2)
    assert server.started
    response = httpx.get(base + "/api/status", timeout=15)
    assert response.status_code == 200, response.text
    for page_path in ("/clip-editor", "/favorite-search"):
        page_response = httpx.get(base + page_path)
        page_response.raise_for_status()
        assert "text/html" in page_response.headers["content-type"]
    favorites_response = httpx.get(base + "/api/favorite-search/favorites")
    favorites_response.raise_for_status()
    assert (Path(sys._MEIPASS) / "scripts/qwen_search_worker.py").is_file()

    # Verify human annotation, LosslessCut round trip, and actual media export
    # against the frozen routes before replacing the installed program.
    original = root / "edit-source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=10:d=4",
         "-c:v", "mpeg4", str(original)], check=True, timeout=30,
    )
    opened = httpx.post(base + "/api/clip-edits/open", json={"video_path": str(original)}, timeout=30)
    opened.raise_for_status()
    source_api = base + "/api/clip-edits/sources/" + opened.json()["source"]["source_id"]
    interval = {"start_sec": 0.5, "end_sec": 2.5}
    saved = httpx.post(source_api + "/segments", json={**interval, "label": "smoke"})
    saved.raise_for_status()
    csv_response = httpx.get(source_api + "/segments.csv")
    csv_response.raise_for_status()
    imported = httpx.post(source_api + "/import", json={"csv_text": csv_response.text})
    imported.raise_for_status()
    assert imported.json()["unchanged"] == 1, imported.text
    exported = httpx.post(source_api + "/export", json={**interval, "format": "webp"}, timeout=60)
    exported.raise_for_status()
    with Image.open(exported.json()["file_path"]) as exported_image:
        assert exported_image.format == "WEBP" and exported_image.n_frames == 20
        exported_image.seek(exported_image.n_frames - 1)
        exported_image.load()

    from app.ui.tabs import review
    review.API_BASE = base
    assert review.PAGE_SIZE == 0
    gallery, info, page, items = review.load_candidate_page(0, folder=str(folder))
    assert len(gallery) == len(items) == 125, info
    assert [item["start_sec"] for item in items] == sorted(item["start_sec"] for item in items)
    assert "Page" not in info
    first = items[0]
    result = review.rate_and_advance(
        first["candidate_id"], "like", "isolated smoke test", first["artifact_path"],
        0, "candidate", str(folder), str(folder.parent), [{"folder": str(folder)}], items,
    )
    assert result[0] == "Rated: liked", result[0]
    assert len(result[4]) == 124
    assert result[5] == items[1]["candidate_id"]
    assert review.undo_last_action().startswith("Undo:")
    assert len(review.load_candidate_page(0, folder=str(folder))[3]) == 125

    folders = review.load_folder_choices(str(folder.parent))
    assert folders[3] == 1, folders
    real_get = review.httpx.get
    def fail_get(*args, **kwargs):
        raise httpx.ReadTimeout("synthetic timeout")
    review.httpx.get = fail_get
    try:
        failed = review.load_folder_choices(str(folder.parent), folders[2])
        assert failed[3] is None and failed[2] == folders[2], failed
        assert "Folder error:" in failed[1], failed
    finally:
        review.httpx.get = real_get

    from app.ui import legacy_candidate_review as legacy
    legacy.API_BASE = base
    assert legacy.PAGE_SIZE == 0
    assert len(legacy.load_candidate_page(0, folder=str(folder))[3]) == 125

    from app.ui.candidate_review import app as ui
    from app.ui.workbench import launch_kwargs
    ui_port = free_port()
    kwargs = launch_kwargs()
    kwargs["server_port"] = ui_port
    ui.launch(prevent_thread_lock=True, quiet=True, **kwargs)
    assert httpx.get(f"http://127.0.0.1:{ui_port}", timeout=20).status_code == 200
    sliders = [c for c in ui.config["components"] if c["props"].get("label") == "Page"]
    assert sliders and all(c["props"].get("visible") is False for c in sliders)

    report = {
        "result": "passed", "frozen": bool(getattr(sys, "frozen", False)),
        "exe": str(Path(sys.executable)), "database": str(Path(db.DB_PATH).resolve()),
        "api_status": 200, "ui_status": 200, "loaded_gifs": len(items),
        "legacy_loaded_gifs": 125, "rating_advance_and_undo": "passed",
        "clip_edit_csv_and_webp": "passed", "favorite_search_page_and_worker": "passed",
        "page_control_hidden": True, "synthetic_data_only": True,
    }
    (root / "smoke_result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report), flush=True)
finally:
    if ui is not None:
        ui.close()
    server.should_exit = True
    thread.join(timeout=15)
