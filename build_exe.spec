# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for GifAgent Web UI exe.

Build:
    uv run --no-sync --group agent python scripts/package_exe.py --check
    See docs/safe-packaging.md for the verified build and recovery workflow.

Output:
    dist/GifAgentUI/GifAgentUI.exe
"""
import os
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

block_cipher = None

# Gradio + Gradio Client need full collection (static assets, templates)
datas = []
binaries = []
hiddenimports = []

for pkg in ["gradio", "gradio_client", "gradio_templates", "safehttpx", "groovy",
            "ffmpy", "pydub", "marker", "pillow", "numpy", "pydantic", "pydantic_core",
            "fastapi", "starlette", "uvicorn", "httpx", "anyio", "h11", "yaml",
            "imagehash", "aiofiles", "sockio",
            # pywebview desktop window (Windows uses EdgeChromium/WinForms backend)
            "webview", "pythonnet", "clr_loader"]:
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# pywebview Windows backend — collect explicitly so PyInstaller finds them
hiddenimports += ["webview.platforms.winforms", "webview.platforms.edgechromium"]

# FastAPI / uvicorn / pydantic hidden imports
hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("fastapi")
hiddenimports += collect_submodules("pydantic")
hiddenimports += ["httpx", "httpx._transports", "httpx._transports.default"]

# App modules — explicitly include script-only imports that PyInstaller's
# static analysis won't find (scripts/ are data files, not analyzed)
hiddenimports += collect_submodules("app")
hiddenimports += collect_submodules("app.task_engine")
hiddenimports += collect_submodules("app.quality_lab")
hiddenimports += [
    "app.services.video_fingerprint",
    "app.services.json_guard",
    "app.services.llm_client",
    "app.services.quality",
    "app.services.embedding",
    "app.services.indexer",
    "app.services.scanner",
    "app.services.preprocess",
    "app.services.scheduler",
    "app.services.vision",
    "app.services.llm",
    "app.services.scorer",
    "app.services.preference_schema",
    "app.services.preference_events",
    "app.services.preference_memory",
    "app.services.preference_evaluation",
    "app.services.preference_types",
    "app.services.candidates",
    "app.services.reranker",
    "app.services.scenario",
    "app.services.clip_dedup",
    "app.services.grid_select",
    "app.services.export_cleanup",
    "app.services.export_paths",
    "app.services.gif_naming",
    # Packaged stage-mode closure: scripts/test_video_adaptive.py is bundled
    # as data (PyInstaller does not statically analyze scripts/), so its
    # direct stage imports must be explicit hidden imports.
    "app.services.clip_merge",
    "app.services.action_pipeline",
    "app.services.export_ranking",
    "app.services.frame_extract",
    "app.services.lighthouse",
    "app.services.gif_encode",
    "app.services.gif_windows",
    "app.services.boundary_snap",
    "app.services.score_calibration",
    "app.services.stage_timing",
    "app.services.transition_candidates",
    "app.services.transition_guard",
    "app.pipeline",
    "app.pipeline.cli",
    "app.pipeline.config",
    "app.pipeline.direct",
    "app.pipeline.export_gif",
    "app.pipeline.prompts",
    "app.pipeline.quality_bridge",
    "app.pipeline.ranking",
    "app.pipeline.scoring",
    "app.pipeline.stage_io",
    "app.pipeline.stage_manifests",
    "app.task_engine.business_config",
    "app.pipeline.stages",
    "app.pipeline.stages.discover",
    "app.pipeline.stages.gif_clip",
    "app.pipeline.stages.materialize",
    "app.pipeline.stages.rank_dedup",
    "app.pipeline.stages.refine",
    "app.pipeline.stages.sample",
    "app.pipeline.stages.synthesize",
    "app.pipeline.stages.vlm",
    "app.pipeline.timing",
    "app.pipeline.vlm_runtime",
    "app.quality_moe",
    "app.quality_moe.config",
    "app.quality_moe.evaluator",
    "app.quality_moe.experts",
    "app.quality_moe.judge",
    "app.quality_moe.models",
    "app.quality_moe.policy",
    "app.quality_moe.repair",
    "app.quality_moe.sampling",
    "app.services.candidate_vectors",
    "app.services.candidate_identity",
    "app.services.candidate_capture",
    "app.services.curve_source_features",
    "app.services.curve_source_runtime",
    "app.services.curve_online",
    "app.services.curve_training",
    "app.services.curve_preference",
    "app.services.learning_jobs",
    "app.services.library_ingest",
    "app.services.vector_math",
    "app.services.potplayer_bookmarks",
    "app.services.library_search",
    "app.services.workbench_schema",
    "app.services.timeline",
    "app.services.media_relink",
    "app.services.collections",
    "app.services.attention",
    "app.services.taste_map",
    "app.services.narrative_curation",
    "app.routers.candidates",
    "app.routers.preference",
    "app.routers.quality_lab",
]

# Phase 4 UI modules (workbench)
for _m in [
    "app.ui.workbench",
    "app.ui.api_client",
    "app.ui.components.common",
    "app.ui.components.timeline",
    "app.ui.tabs.today",
    "app.ui.tabs.control",
    "app.ui.tabs.review",
    "app.ui.tabs.search",
    "app.ui.tabs.collections",
    "app.ui.tabs.lab",
    "app.ui.tabs.settings",
    "app.ui.tabs.profile",
]:
    hiddenimports.append(_m)

# Include config file, scripts, and app package data
datas += [("configs/models.yaml", "configs")]
datas += [("scripts", "scripts")]
# ``app`` is a namespace package, so collect_data_files("app") can skip it.
# Keep UI assets explicit so the frozen workbench can load them at runtime.
datas += [("app/ui/static/layout.css", "app/ui/static")]
datas += [("app/ui/static/favorite_search.html", "app/ui/static")]
datas += collect_data_files("app")

a = Analysis(
    ["app/ui/launcher.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Heavy model inference stays in the external .venv-spike worker.
    # OpenCV remains required by the regular export/transition pipeline
    # (boundary_snap -> temporal_evidence), including stage-script startup.
    excludes=[
        "onnxruntime",
        "onnxruntime_directml",
        "torch",
        "torchvision",
        "scripts.continuity_spike_backend_real",
        "scripts.continuity_spike_runtime",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GifAgentUI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,  # keep console open so user sees logs
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="GifAgentUI",
)
