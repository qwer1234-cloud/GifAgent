# Windows EXE 打包与恢复

推送源码不会更新安装版。仅在需要发布 Windows 程序时执行下列操作。发布前请关闭 GifAgent UI 和 Worker。

先按[完整验证环境](architecture.md#改动后的验证)准备 Python 3.12 及以上、`dev` 与 `agent` 依赖及媒体工具。打包还需要在同一解释器中安装 PyInstaller，例如运行 `uv pip install --python .venv/Scripts/python.exe PyInstaller`。下面的命令使用 `--no-sync`，沿用已经准备好的环境。

第一条命令只做预检。第二条会执行备份、构建和安装。

```powershell
uv run --no-sync --group agent python scripts/package_exe.py --check
uv run --no-sync --group agent python scripts/package_exe.py
```

`--check` 列出 GIF 备份目录、数据库锁路径、运行进程和可用空间。第二条命令备份 GIF，运行回归测试，构建 EXE，并分别在暂存目录和安装位置使用合成素材测试桌面 UI 与导出流程。`scripts/rebuild_exe.sh` 调用同一入口。

## 只验证源码

在项目根目录运行 `python -m scripts.check_offline`。可在命令末尾追加测试路径或节点名。每次运行都在 `scratch/offline_*` 新建独立目录，产生 `tests.log`、`tests.xml`、`blocked.log` 和 `summary.json`。原始测试日志可能包含本地路径和测试参数，分享前请检查。

该命令复用隔离配置，不启动发布、安装或备份。它检查 Python 进程内的常见联网及模型启动操作，允许本机测试服务。原生外部程序或未继承 Python 启动配置的进程不在此检查范围内。即使业务代码捕获了错误，留下拦截记录也会导致检查失败。

两种入口都会清除继承的 `PYTEST_ADDOPTS`。测试退出码异常、没有用例、所有用例都跳过，或 JUnit 包含任意失败或错误，均会阻止通过。两项历史失败已取消豁免。发布仍需执行完整的备份、构建和安装验证。

## GIF 备份范围

- 读取项目和安装目录各自的 `configs/models.yaml`。备份范围包括两处默认的 `data/exports`、显式配置的 `paths.exports_dir` 与 `export_base_dir`，以及桌面 `entertainment/favorite_gifs`。
- 递归复制这些目录中扩展名为 `.gif` 的成品，忽略扩展名大小写。导出目录的 junction 会解析到目标，重叠目录只遍历一次。没有 GIF 时也生成清单，数量为 0。
- 复制每个 GIF 时计算 SHA-256，并校验备份副本的大小及摘要。复制或校验失败会在安装前停止。发布报告记录备份位置、文件数和字节数。
- 运行数据库、配置、索引、帧缓存、任务工作区和 WebP 均在此次备份范围之外。安装前后省去生产数据盘点、SQLite 快照及全量哈希比对。
- 维护锁和程序替换日志继续生效。安装仅移动 `GifAgentUI.exe`、`_internal` 和 `version_manifest.json`。源码与程序文件的摘要用于标识构建和恢复程序。

## 查看结果与恢复

`.packaging/releases/<发布编号>/report.json` 的 `status=complete` 表示安装与测试完成。测试和构建日志位于 `build/packaging/<发布编号>/`。GIF 备份保存在 `.packaging/backups/<发布编号>/`，可按 `backup.json` 中的 `files[].source` 与 `files[].copy` 找回每份文件。

```powershell
# 按需重新验证备份副本，也兼容旧版全量备份
uv run --no-sync --group agent python scripts/package_exe.py --verify-backup <发布编号>
# 恢复中断的程序替换
uv run --no-sync --group agent python scripts/package_exe.py --recover <发布编号>
# 回滚已发布程序
uv run --no-sync --group agent python scripts/package_exe.py --rollback <发布编号>
```

回滚使用发布目录中的旧程序，保留用户当前的评分和导出文件。历史备份和发布记录由用户保管。
