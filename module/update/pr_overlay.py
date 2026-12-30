"""打包发行版专用的 PR 补丁 Overlay 加载器。

仅依赖 Python 标准库与 `utils.paths`，严禁使用 `importlib.import_module` / `__import__`，
以确保通过 `tests/test_utils/test_pyinstaller_imports.py` 静态打包校验。
"""
from __future__ import annotations

import importlib.abc
import importlib.util
import json
import os
import sys
from pathlib import Path

from utils import paths

STATE_FILE_NAME = "state.json"
OVERLAY_DIR_NAME = "overlay"
DISABLE_ENV = "M7A_DISABLE_PR_OVERLAY"


class _PROverlayFinder(importlib.abc.MetaPathFinder):
    """在 PyInstaller 冻结态下优先从 pr_patches/overlay 加载被 PR 修改的 Python 模块。"""

    def __init__(self, overlay_dir: Path, removed_modules: set[str] | None = None):
        self.overlay_dir = overlay_dir
        self.removed_modules = frozenset(removed_modules or ())

    def find_spec(self, fullname: str, path=None, target=None):
        del path, target
        if fullname in self.removed_modules:
            raise ModuleNotFoundError(f"模块 {fullname} 已被 PR 融合补丁移除", name=fullname)

        parts = fullname.split(".")
        if not parts or parts[0] not in ("app", "module", "tasks", "utils"):
            return None

        pkg_dir = self.overlay_dir.joinpath(*parts)
        pkg_init = pkg_dir / "__init__.py"
        if pkg_init.is_file():
            return importlib.util.spec_from_file_location(
                fullname,
                str(pkg_init),
                submodule_search_locations=[str(pkg_dir)],
            )

        mod_file = pkg_dir.with_suffix(".py")
        if mod_file.is_file():
            return importlib.util.spec_from_file_location(fullname, str(mod_file))

        # 若 overlay 目录里存在该包的子目录（例如仅覆盖了子模块但没改 __init__.py），
        # 返回 None 交给底层 Finder 处理主包，子模块导入时会再次经过本 Finder。
        return None


def _read_local_version() -> str:
    try:
        version_path = paths.resource_dir() / "assets" / "config" / "version.txt"
        return version_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _save_state_safe(state_path: Path, state: dict) -> None:
    if paths.readonly_role():
        return
    try:
        tmp_path = state_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, state_path)
    except OSError:
        pass


def _remove_existing_finders() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _PROverlayFinder)]


def uninstall_pr_overlay() -> None:
    """移除当前进程已挂载的 PR Overlay Finder（主要用于测试清理）。"""
    _remove_existing_finders()


def get_active_pr_merge_state(
    *,
    patches_dir: str | Path | None = None,
    local_version: str | None = None,
) -> dict | None:
    """读取当前有效的 PR 融合状态；未融合或软件版本已升级时返回 None。"""
    root = Path(patches_dir) if patches_dir is not None else Path(paths.pr_patches_dir())
    state_path = root / STATE_FILE_NAME
    if not state_path.is_file():
        return None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not state.get("active"):
        return None
    if not state.get("prs"):
        return None
    current_version = _read_local_version() if local_version is None else str(local_version).strip()
    base_version = str(state.get("base_version") or "").strip()
    if current_version and base_version and current_version != base_version:
        return None
    return state


def is_pr_merged_version(
    *,
    patches_dir: str | Path | None = None,
    local_version: str | None = None,
) -> bool:
    """当前运行的是否为 PR 融合版本。"""
    return get_active_pr_merge_state(patches_dir=patches_dir, local_version=local_version) is not None


def install_pr_overlay(
    *,
    force: bool = False,
    patches_dir: str | Path | None = None,
    local_version: str | None = None,
) -> dict | None:
    """检查并按需挂载 PR Overlay 加载器。

    - 默认仅在冻结态（PyInstaller 打包版）启用；
    - 环境变量 `M7A_DISABLE_PR_OVERLAY=1` 时跳过（安全逃生口）；
    - 当本地版本已与 `state.json` 记录的 `base_version` 不一致时，自动停用熔断，
      避免软件升级后旧 PR 补丁覆盖新版本代码。
    """
    if os.environ.get(DISABLE_ENV, "").strip() in ("1", "true", "TRUE"):
        return None
    if not force and not getattr(sys, "frozen", False):
        return None

    root = Path(patches_dir) if patches_dir is not None else Path(paths.pr_patches_dir())
    state_path = root / STATE_FILE_NAME
    if not state_path.is_file():
        return None

    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if not isinstance(state, dict) or not state.get("active"):
        return None
    if state.get("mode") != "overlay":
        return None

    current_version = _read_local_version() if local_version is None else str(local_version).strip()
    base_version = str(state.get("base_version") or "").strip()
    if current_version and base_version and current_version != base_version:
        state["active"] = False
        state["disabled_reason"] = "version_changed"
        state["disabled_at_version"] = current_version
        _save_state_safe(state_path, state)
        _remove_existing_finders()
        return None

    overlay_dir = root / OVERLAY_DIR_NAME
    if not overlay_dir.is_dir():
        return None

    removed_modules = {
        str(mod) for mod in (state.get("removed_modules") or ()) if isinstance(mod, str) and mod
    }
    _remove_existing_finders()
    sys.meta_path.insert(0, _PROverlayFinder(overlay_dir, removed_modules=removed_modules))
    return state
