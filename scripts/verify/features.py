"""One feature map for both the human-readable index and focused test selection."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Feature:
    journey: str
    entry: str
    expected: str
    tests: tuple[str, ...]


FEATURES = {
    "core": Feature(
        "项目边界与离线环境", "app/main.py", "路由、分层、打包依赖与验证工具的自检通过",
        ("test_application_boundaries.py", "test_ui_api_contracts.py", "test_offline_check.py",
         "test_verification.py", "task_engine/test_packaged_stage_imports.py"),
    ),
    "startup": Feature(
        "启动 → 初始化资料库 → 桌面同步", "app/ui/launcher.py", "已提交的 WAL 数据可见，已有库不被替换",
        ("test_library_seed.py", "test_runtime_lock.py", "test_launcher*.py", "test_startup_schema.py",
         "test_desktop_export_sync.py", "mutation/test_mut_desktop_export_sync.py"),
    ),
    "today": Feature(
        "今日 → 刷新待办 → 打开详情", "app/ui/tabs/today.py", "待办可追溯到有效接口，数据源异常时显示警告",
        ("test_attention_inbox.py", "test_workbench_structure.py", "test_media_route_contracts.py"),
    ),
    "queue": Feature(
        "队列 → 提交、取消、重试", "app/task_engine/worker.py", "慢阶段结束后下游继续执行，过期租约不能提交",
        ("task_engine", "test_tasks_api.py", "test_control_task_api.py", "test_batch*.py",
         "test_video_batch*.py", "test_ui_refresh.py", "test_inspect_task_recovery.py"),
    ),
    "pipeline": Feature(
        "采样 → 评分 → 合成 → 去重", "app/pipeline/stages/sample.py", "直接和分阶段模式保留相同证据与窗口",
        ("test_adaptive*.py", "test_action*.py", "test_direct*.py", "test_frame_extract.py",
         "test_two_tier_scoring.py", "test_clip_*.py", "test_dedup_trace.py", "test_transition*.py",
         "test_lighthouse_union_pipeline.py", "test_temporal_evidence.py", "test_pipeline*.py",
         "task_engine/test_stage_inputs.py", "property", "quality_moe"),
    ),
    "delivery": Feature(
        "编码 → 发布 → 资料库入库", "app/pipeline/stages/materialize.py", "区分零片段、成功发布、待修复与重复执行",
        ("task_engine/test_materialize*.py", "task_engine/test_full_production_stage_chain.py",
         "task_engine/test_published_clip_cleanup.py", "test_library_ingest.py", "test_export*.py",
         "test_gif*.py", "test_potplayer_bookmarks.py", "test_candidate_capture*.py"),
    ),
    "review": Feature(
        "审核 → 时间顺序与推荐 → 评分、收藏、撤销", "app/ui/tabs/review.py",
        "默认按时间，可切回原位置，草稿按候选隔离，评分重试不重复写，收藏后前进且能用刚收藏的片段找相似",
        ("test_review*.py", "test_active_review*.py", "test_candidate_review*.py", "test_candidates_api.py",
         "test_candidate_identity.py", "test_candidate_materialization.py", "test_candidate_preview_paths.py",
         "test_favorite_review.py", "test_favorite_correction_recovery.py", "test_ui_refresh.py"),
    ),
    "editor": Feature(
        "原片精调与补标 → 预览、保存、导出", "app/routers/clip_edits.py",
        "上下文预览不改选区，保存刷新恢复同一条记录，重导保持所选区间",
        ("test_clip_edits.py", "test_clip_editor_context.py", "test_candidate_preview_paths.py"),
    ),
    "search": Feature(
        "搜索 → 筛选 → 时间线与收藏找片段", "app/ui/tabs/search.py", "分页、排序和向量角色正确，预览只包含同一来源",
        ("test_library_search*.py", "test_favorite_search*.py", "test_timeline.py", "property/test_timeline.py",
         "test_search_fts_improvements.py", "test_workbench*.py", "test_inspect_search_index.py",
         "test_indexer_manifest.py", "test_media_relink.py", "mutation/test_mut_timeline.py"),
    ),
    "collections": Feature(
        "合集 → 创建、刷新、冻结、导出", "app/services/collections.py", "保留筛选与权重，冻结版本可重复导出",
        ("test_collections.py", "test_workbench*.py", "mutation/test_mut_collections.py",
         "test_creative_curation.py", "test_search_fts_improvements.py"),
    ),
    "settings": Feature(
        "设置 → 保存、重新加载、测试连接", "app/ui/tabs/settings.py", "读取已保存模型，配置损坏时保留原文件",
        ("test_settings_runtime.py", "test_config_help_annotations.py", "test_adaptive_config.py",
         "test_direct_synthesis.py", "test_ollama*.py", "test_review_entrypoint_architecture.py"),
    ),
    "learning": Feature(
        "反馈 → 画像、向量与曲线学习", "app/services/learning_jobs.py", "评分证据与检索向量分开，晋级条件可重放",
        ("test_curve*.py", "test_preference*.py", "test_learning*.py", "test_profile*.py",
         "test_candidate_vector*.py", "test_vector_health.py", "test_favorite_rank*.py",
         "test_embedding*.py", "test_rank*.py", "test_review_vector_selection.py"),
    ),
    "lab": Feature(
        "实验室 → 对照、盲评、晋级", "app/routers/quality_lab.py", "实验数据隔离，比较报告可核验",
        ("quality_lab", "test_quality_lab*.py", "test_lighthouse*.py", "test_score_calibration.py"),
    ),
    "agent": Feature(
        "Agent 工具 → 提交、状态、结果和独立截取", "app/agent/task_tools.py", "受控推理和真实转码覆盖正常与零结果链路",
        ("agent", "task_engine/test_execution*.py", "task_engine/test_result_snapshots.py",
         "test_execution_defensive_equivalence.py"),
    ),
    "memory": Feature(
        "Agent 记忆 → 找回任务、遗忘、同片偏好建议", "app/agent/memory.py",
        "任务重新鉴权、忘记不删任务、排除同源反馈、原前三顺序默认保留，预览不写库",
        ("agent", "test_agent_memory*.py", "test_preference_read_dependencies.py",
         "test_review_vector_selection.py", "task_engine/test_execution*.py"),
    ),
    "lighthouse-timing": Feature(
        "离线诊断 → Lighthouse 首跑与复跑", "scripts/lighthouse_timing.py",
        "只用合成视频与模型替身核对采样结果、阶段耗时和失败边界",
        ("test_lighthouse_timing.py", "test_lighthouse_union_pipeline.py"),
    ),
    "preference-replay": Feature(
        "离线诊断 → 收藏与普通喜欢分开验证", "scripts/preference_replay/__main__.py",
        "固定候选，排除同源与未完成历史，保护原分前三，分别核对收藏和普通喜欢的进出",
        ("test_preference_replay.py", "test_agent_memory.py"),
    ),
    "release": Feature(
        "发布前检查与恢复", "scripts/package_exe.py", "仅运行隔离的打包契约测试，不构建或替换安装版",
        ("test_safe_packaging.py", "test_runtime_lock.py", "test_version_manifest.py",
         "test_launcher*.py", "task_engine/test_packaged_stage_imports.py"),
    ),
}


def targets(repo: Path, areas: list[str]) -> list[str]:
    """Fail on a stale map entry. Avoid collecting the same module twice."""
    paths: set[Path] = set()
    for area in ["core", *areas]:
        feature = FEATURES[area]
        if not (repo / feature.entry).is_file():
            raise ValueError(f"Update {area} entry: {feature.entry}")
        for pattern in feature.tests:
            matches = list((repo / "tests").glob(pattern))
            if not matches:
                raise ValueError(f"Update {area} test target: tests/{pattern}")
            paths.update(matches)
    return sorted(p.relative_to(repo).as_posix() for p in paths if not paths.intersection(p.parents))
