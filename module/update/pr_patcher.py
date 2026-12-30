"""纯 Python 补丁融合与多 PR 冲突预检引擎。

不依赖外部 git 可执行文件，也不导入 PySide6 / qfluentwidgets / module.config，
负责 Unified Diff 解析与精确应用、行尾保真、路径与安全策略校验、二进制三方校验、
单 PR 与当前版本冲突检测、多 PR 两两双向顺序一致性冲突检测，以及融合后语法校验。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Callable, Literal

from ruamel.yaml import YAML

ConflictKind = Literal["base_conflict", "pr_conflict", "unsupported", "security", "syntax_error"]
RiskKind = Literal["override_base", "override_pr", "delete_override"]
TargetLayer = Literal["workspace", "overlay", "asset", "skip", "unsupported"]

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_PROTECTED_PREFIXES = (
    ".git/",
    "userdata/",
    "logs/",
    "3rdparty/webbrowser/userprofile/",
)
_PROTECTED_EXACT = frozenset({
    ".git",
    "userdata",
    "logs",
    "3rdparty/webbrowser/userprofile",
})

_DANGEROUS_EXTENSIONS = frozenset({
    ".exe",
    ".dll",
    ".pyd",
    ".so",
    ".dylib",
    ".msi",
    ".scr",
    ".com",
    ".bat",
    ".cmd",
    ".ps1",
})

_DEPENDENCY_FILES = frozenset({
    "pyproject.toml",
    "requirements.txt",
    "uv.lock",
})

_FROZEN_UNSUPPORTED_EXACT = frozenset({
    "app.py",
    "main.py",
    "updater.py",
    "build.py",
    "dynamic_guide.py",
    "pyproject.toml",
    "requirements.txt",
    "uv.lock",
    "assets/config/version.txt",
})

_FROZEN_SKIP_PREFIXES = (
    "tests/",
    "docs/",
    ".github/",
    "android/",
    "website/",
    "tools/",
)

_FROZEN_SKIP_EXACT = frozenset({
    "agents.md",
    "contributing.md",
    "i18n.md",
    "license",
    "dockerfile",
    "docker-compose.yml",
    "entrypoint.sh",
    ".gitignore",
    ".dockerignore",
    ".gitmodules",
    ".nojekyll",
    "404.html",
    "apple-touch-icon.png",
    "cname",
    "favicon.ico",
    "index.html",
    "robots.txt",
    "sitemap.xml",
})

_FROZEN_OVERLAY_PREFIXES = ("app/", "module/", "tasks/", "utils/")


class HunkApplyError(ValueError):
    """Unified Diff hunk 无法精确唯一应用到目标文本。"""


@dataclass(frozen=True)
class DiffHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[str, ...]
    old_no_trailing_newline: bool = False
    new_no_trailing_newline: bool = False


@dataclass(frozen=True)
class PRFileChange:
    filename: str
    status: str  # "added" | "modified" | "removed" | "renamed"
    patch: str | None = None
    previous_filename: str | None = None
    additions: int = 0
    deletions: int = 0
    is_binary: bool = False
    head_bytes: bytes | None = None
    base_blob_sha: str | None = None
    head_blob_sha: str | None = None
    head_text: str | None = None
    raw_url: str = ""
    note: str = ""


@dataclass(frozen=True)
class PRPatchBundle:
    number: int
    title: str
    head_sha: str
    base_ref: str
    files: tuple[PRFileChange, ...] = ()
    html_url: str = ""
    head_repo: str = ""


@dataclass(frozen=True)
class FileConflict:
    filename: str
    reason: str
    kind: ConflictKind
    pr_numbers: tuple[int, ...] = ()


@dataclass(frozen=True)
class MergeRiskNotice:
    filename: str
    kind: RiskKind
    pr_numbers: tuple[int, ...]
    reason: str


@dataclass(frozen=True)
class MergedFileAction:
    filename: str
    action: str  # "add" | "modify" | "remove" | "rename"
    content: bytes | None = None
    previous_filename: str | None = None
    target_layer: TargetLayer = "workspace"


@dataclass
class MergePlanResult:
    ok: bool
    selected_prs: tuple[int, ...] = ()
    conflicts: list[FileConflict] = field(default_factory=list)
    risks: list[MergeRiskNotice] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    actions: list[MergedFileAction] = field(default_factory=list)
    touched_by_pr: dict[int, tuple[str, ...]] = field(default_factory=dict)


BaseReader = Callable[[str], bytes | None]
HeadReader = Callable[[PRPatchBundle, PRFileChange], bytes | None]


def compute_git_blob_sha1(data: bytes) -> str:
    """计算标准 Git blob SHA-1（用于与 GitHub 返回的 blob sha 做一致性校验）。"""
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def normalize_repo_path(path: str) -> str:
    """规范化仓库相对路径字符串（仅用于校验前预处理，不吞掉非法字符）。"""
    return path.strip()


def validate_repo_relative_path(path: str) -> tuple[bool, str, str]:
    """校验仓库相对路径是否合法且安全。

    返回 (是否合法, 原因描述, 规范化后的 POSIX 路径)。
    """
    if not path or not isinstance(path, str):
        return False, "路径为空", ""
    if "\x00" in path:
        return False, "路径包含空字节", ""
    if "\\" in path:
        return False, "路径不允许包含反斜杠", ""
    if path.startswith("/"):
        return False, "不允许使用绝对路径", ""
    if ":" in path:
        return False, "不允许包含驱动器盘符或冒号", ""

    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False, "路径包含非法片段或目录穿越（..）", ""

    normalized = PurePosixPath(*parts).as_posix()
    lower = normalized.casefold()

    if lower in _PROTECTED_EXACT or any(lower.startswith(prefix) for prefix in _PROTECTED_PREFIXES):
        return False, f"禁止修改受保护目录：{normalized}", ""

    ext = PurePosixPath(lower).suffix
    if ext in _DANGEROUS_EXTENSIONS:
        return False, f"出于安全策略，已拦截可执行或二进制模块文件（{ext}）：{normalized}", ""

    return True, "", normalized


def classify_file_for_mode(
    filename: str,
    *,
    frozen: bool = False,
    macos_bundle: bool = False,
) -> tuple[TargetLayer, str]:
    """按运行模式判定文件归属层。

    返回 (target_layer, reason)。
    """
    valid, reason, normalized = validate_repo_relative_path(filename)
    if not valid:
        return "unsupported", reason

    lower = normalized.casefold()
    if not frozen:
        return "workspace", ""

    if lower in _FROZEN_SKIP_EXACT or any(lower.startswith(prefix) for prefix in _FROZEN_SKIP_PREFIXES):
        return "skip", "非桌面运行期文件，已在发行版模式安全跳过"
    if re.fullmatch(r"readme(?:_[a-z]{2})?\.md", lower):
        return "skip", "说明文档，已在发行版模式安全跳过"

    if lower in _FROZEN_UNSUPPORTED_EXACT or lower.endswith(".spec"):
        return "unsupported", f"当前运行的是打包发行版，无法热替换入口/构建/版本文件：{normalized}"
    if lower.startswith("assets/binary/"):
        return "unsupported", f"当前运行的是打包发行版，不允许覆盖内置二进制组件：{normalized}"

    if lower.endswith(".py") and any(lower.startswith(prefix) for prefix in _FROZEN_OVERLAY_PREFIXES):
        return "overlay", ""

    if lower.startswith("assets/"):
        if macos_bundle:
            return "unsupported", f"macOS .app 应用包为只读签名目录，无法直接修改资源文件：{normalized}"
        return "asset", ""

    return "unsupported", f"当前运行的是打包发行版，暂不支持热替换该路径：{normalized}"


def parse_unified_patch(patch_text: str) -> list[DiffHunk]:
    """解析 GitHub API 或 difflib 返回的 Unified Diff 片段。"""
    if not patch_text:
        return []

    raw_lines = patch_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    hunks: list[DiffHunk] = []
    i = 0
    total = len(raw_lines)

    while i < total:
        line = raw_lines[i]
        match = _HUNK_HEADER_RE.match(line)
        if not match:
            i += 1
            continue

        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        i += 1

        hunk_lines: list[str] = []
        old_no_nl = False
        new_no_nl = False
        last_kind = ""

        while i < total:
            cur = raw_lines[i]
            if cur.startswith("@@ ") or cur.startswith("diff --git "):
                break
            if cur.startswith("\\ No newline at end of file"):
                if last_kind == "-":
                    old_no_nl = True
                elif last_kind == "+":
                    new_no_nl = True
                elif last_kind == " ":
                    old_no_nl = True
                    new_no_nl = True
                i += 1
                continue
            if cur == "" and i == total - 1:
                i += 1
                continue
            if not cur:
                # GitHub patch 中空上下文行偶发省略前导空格
                hunk_lines.append(" ")
                last_kind = " "
                i += 1
                continue
            prefix = cur[0]
            if prefix in (" ", "+", "-"):
                hunk_lines.append(cur)
                last_kind = prefix
                i += 1
                continue
            raise HunkApplyError(f"无法识别的补丁行格式：{cur!r}")

        actual_old = sum(1 for item in hunk_lines if item[0] in (" ", "-"))
        actual_new = sum(1 for item in hunk_lines if item[0] in (" ", "+"))
        if actual_old != old_count or actual_new != new_count:
            raise HunkApplyError(
                f"补丁 hunk 行数不匹配：声明 -{old_count},+{new_count}，实际 -{actual_old},+{actual_new}"
            )

        hunks.append(DiffHunk(
            old_start=old_start,
            old_count=old_count,
            new_start=new_start,
            new_count=new_count,
            lines=tuple(hunk_lines),
            old_no_trailing_newline=old_no_nl,
            new_no_trailing_newline=new_no_nl,
        ))

    return hunks


def _detect_eol(text: str) -> str:
    crlf_count = text.count("\r\n")
    lf_only_count = text.count("\n") - crlf_count
    if crlf_count > lf_only_count:
        return "\r\n"
    return "\n"


def _split_lines_lf(text: str) -> tuple[list[str], bool]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return [], False
    has_trailing_nl = normalized.endswith("\n")
    lines = normalized.split("\n")
    if has_trailing_nl:
        lines.pop()
    return lines, has_trailing_nl


def _join_lines(lines: list[str], has_trailing_nl: bool, eol: str) -> str:
    if not lines:
        return ""
    body = eol.join(lines)
    return body + (eol if has_trailing_nl else "")


def _find_hunk_position(
    lines: list[str],
    old_block: list[str],
    preferred_index: int,
) -> int:
    """严格匹配 hunk 的 old_block。

    首选 preferred_index；若因其他 PR 修改了文件上方导致行号偏移，
    仅当上下文至少包含 2 行且含非空行、且在文件内匹配位置严格唯一时才允许偏移定位。
    """
    block_len = len(old_block)
    if block_len == 0:
        if 0 <= preferred_index <= len(lines):
            return preferred_index
        raise HunkApplyError(f"纯新增 hunk 目标行号越界（第 {preferred_index + 1} 行，文件共 {len(lines)} 行）")

    if 0 <= preferred_index and preferred_index + block_len <= len(lines):
        if lines[preferred_index:preferred_index + block_len] == old_block:
            return preferred_index

    if block_len < 2 or not any(line.strip() for line in old_block):
        raise HunkApplyError(
            f"第 {preferred_index + 1} 行附近的上下文与当前版本不一致（且上下文过短，无法安全偏移定位）"
        )

    matches = [
        idx for idx in range(0, len(lines) - block_len + 1)
        if lines[idx:idx + block_len] == old_block
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise HunkApplyError(f"第 {preferred_index + 1} 行附近的上下文与当前版本不一致")
    raise HunkApplyError(f"第 {preferred_index + 1} 行附近的补丁上下文在文件中匹配到 {len(matches)} 处，存在歧义")


def apply_hunks_to_text(base_text: str, hunks: list[DiffHunk]) -> tuple[str, list[tuple[int, int]]]:
    """将 Unified Diff hunks 精确应用到 base_text，保留原有行尾风格。

    返回 (merged_text, applied_ranges)，applied_ranges 为各 hunk 匹配的原文件行区间 (start, end)。
    """
    if not hunks:
        return base_text, []

    eol = _detect_eol(base_text)
    lines, has_trailing_nl = _split_lines_lf(base_text)
    applied_ranges: list[tuple[int, int]] = []
    cumulative_offset = 0

    for hunk in hunks:
        old_block = [item[1:] for item in hunk.lines if item[0] in (" ", "-")]
        new_block = [item[1:] for item in hunk.lines if item[0] in (" ", "+")]

        # Git 的 pure-add hunk 常使用 @@ -0,0 +1,N @@
        base_index = 0 if hunk.old_start == 0 else hunk.old_start - 1
        preferred = base_index + cumulative_offset
        pos = _find_hunk_position(lines, old_block, preferred)

        end_pos = pos + len(old_block)
        applied_ranges.append((pos, end_pos))
        lines[pos:end_pos] = new_block
        cumulative_offset = (pos - base_index) + (len(new_block) - len(old_block))

        # 仅当 hunk 触及原文件末尾（或原文件为空）时同步末尾换行状态
        if end_pos == len(lines) - len(new_block) + len(old_block):
            if hunk.new_no_trailing_newline:
                has_trailing_nl = False
            elif hunk.old_no_trailing_newline and not hunk.new_no_trailing_newline and new_block:
                has_trailing_nl = True
            elif not base_text and new_block and not hunk.new_no_trailing_newline:
                has_trailing_nl = True

    return _join_lines(lines, has_trailing_nl, eol), applied_ranges


def _decode_utf8(data: bytes, filename: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HunkApplyError(f"文件 {filename} 不是有效的 UTF-8 文本：{exc}") from exc


def _apply_change_to_state(
    change: PRFileChange,
    state: dict[str, bytes | None],
    base_reader: BaseReader,
) -> tuple[bool, str]:
    """将单个 PRFileChange 应用到虚拟文件状态字典中。

    state[path] 为 None 表示该文件在虚拟工作区中已被删除/不存在。
    """
    def _read(path: str) -> bytes | None:
        if path in state:
            return state[path]
        return base_reader(path)

    status = change.status.lower()
    target = change.filename
    prev = change.previous_filename

    if status == "added":
        existing = _read(target)
        if change.is_binary:
            if change.head_bytes is None:
                return False, f"二进制新增文件缺少内容：{target}"
            if existing is not None and existing != change.head_bytes:
                return False, f"文件已存在且内容与 PR 新增内容不同：{target}"
            state[target] = change.head_bytes
            return True, ""

        if change.head_text is not None:
            new_bytes = change.head_text.encode("utf-8")
        elif change.patch is not None:
            try:
                hunks = parse_unified_patch(change.patch)
                merged, _ = apply_hunks_to_text("", hunks)
            except HunkApplyError as exc:
                return False, f"{target}：{exc}"
            new_bytes = merged.encode("utf-8")
        else:
            return False, f"新增文件缺少补丁或完整内容：{target}"

        if existing is not None and existing != new_bytes:
            return False, f"文件在当前版本已存在且内容不同：{target}"
        state[target] = new_bytes
        return True, ""

    if status == "removed":
        existing = _read(target)
        if existing is None:
            return True, ""  # 已被删除视为幂等无冲突
        if change.is_binary:
            if change.base_blob_sha and compute_git_blob_sha1(existing) != change.base_blob_sha:
                return False, f"二进制文件在当前版本已变化，无法安全删除：{target}"
            state[target] = None
            return True, ""

        if change.patch is not None:
            try:
                hunks = parse_unified_patch(change.patch)
                apply_hunks_to_text(_decode_utf8(existing, target), hunks)
            except HunkApplyError as exc:
                return False, f"当前版本中的 {target} 与待删除内容不一致：{exc}"
        elif change.base_blob_sha and compute_git_blob_sha1(existing) != change.base_blob_sha:
            return False, f"当前版本中的 {target} 已变化，无法安全删除"
        state[target] = None
        return True, ""

    if status == "renamed":
        if not prev:
            return False, f"重命名文件缺少原路径：{target}"
        src_bytes = _read(prev)
        if src_bytes is None:
            if _read(target) is not None and not change.patch:
                return True, ""
            return False, f"找不到重命名源文件：{prev}"
        if change.is_binary:
            if change.head_bytes is None:
                return False, f"二进制重命名文件缺少目标内容：{target}"
            if change.base_blob_sha and compute_git_blob_sha1(src_bytes) != change.base_blob_sha:
                if src_bytes != change.head_bytes:
                    return False, f"二进制文件在当前版本已变化：{prev}"
            existing_dst = _read(target)
            if existing_dst is not None and existing_dst != change.head_bytes:
                return False, f"重命名目标文件已存在且内容不同：{target}"
            state[prev] = None
            state[target] = change.head_bytes
            return True, ""

        if change.patch:
            try:
                hunks = parse_unified_patch(change.patch)
                merged, _ = apply_hunks_to_text(_decode_utf8(src_bytes, prev), hunks)
            except HunkApplyError as exc:
                return False, f"{prev} -> {target}：{exc}"
            new_bytes = merged.encode("utf-8")
        else:
            new_bytes = src_bytes
        existing_dst = _read(target)
        if existing_dst is not None and existing_dst != new_bytes:
            return False, f"重命名目标文件已存在且内容不同：{target}"
        state[prev] = None
        state[target] = new_bytes
        return True, ""

    # modified / copied / changed
    existing = _read(target)
    if existing is None:
        return False, f"当前版本中找不到待修改的文件：{target}"

    if change.is_binary:
        if change.head_bytes is None:
            return False, f"二进制文件缺少目标内容：{target}"
        current_sha = compute_git_blob_sha1(existing)
        if change.head_blob_sha and current_sha == change.head_blob_sha:
            state[target] = existing
            return True, ""
        if existing == change.head_bytes:
            state[target] = existing
            return True, ""
        if change.base_blob_sha and current_sha != change.base_blob_sha:
            return False, f"二进制文件与当前版本基准不一致，存在冲突：{target}"
        state[target] = change.head_bytes
        return True, ""

    if change.patch is None:
        if change.head_text is not None:
            target_bytes = change.head_text.encode("utf-8")
            if existing == target_bytes:
                state[target] = existing
                return True, ""
        return False, f"缺少可用补丁数据，无法安全合并：{target}"

    try:
        hunks = parse_unified_patch(change.patch)
        merged, _ = apply_hunks_to_text(_decode_utf8(existing, target), hunks)
    except HunkApplyError as exc:
        return False, f"{target}：{exc}"
    state[target] = merged.encode("utf-8")
    return True, ""


def _touched_paths(change: PRFileChange) -> set[str]:
    paths = {change.filename}
    if change.previous_filename:
        paths.add(change.previous_filename)
    return paths


def _validate_merged_content(filename: str, content: bytes) -> str | None:
    """对融合后的文本产物做基本语法/结构校验，返回错误原因或 None。"""
    lower = filename.casefold()
    if lower.endswith(".py"):
        try:
            source = content.decode("utf-8")
            compile(source, filename, "exec")
        except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
            return f"Python 语法校验失败：{exc}"
    elif lower.endswith(".json"):
        try:
            json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return f"JSON 格式校验失败：{exc}"
    elif lower.endswith((".yaml", ".yml")):
        try:
            YAML(typ="safe").load(content.decode("utf-8"))
        except Exception as exc:
            return f"YAML 格式校验失败：{exc}"
    return None


def _filter_bundle_files(
    bundle: PRPatchBundle,
    *,
    frozen: bool,
    macos_bundle: bool,
) -> tuple[list[tuple[PRFileChange, TargetLayer]], list[FileConflict], list[str], list[str]]:
    """对单个 PR 的变更清单进行路径安全检查与运行模式分类。"""
    active: list[tuple[PRFileChange, TargetLayer]] = []
    conflicts: list[FileConflict] = []
    skipped: list[str] = []
    warnings: list[str] = []

    for change in bundle.files:
        paths_to_check = [change.filename]
        if change.previous_filename:
            paths_to_check.append(change.previous_filename)

        blocked = False
        normalized_paths: list[str] = []
        primary_layer: TargetLayer = "workspace"
        for p in paths_to_check:
            ok, reason, normalized = validate_repo_relative_path(p)
            if not ok:
                kind: ConflictKind = "security" if ("可执行" in reason or "受保护" in reason or "穿越" in reason or "绝对" in reason) else "unsupported"
                conflicts.append(FileConflict(p, f"PR #{bundle.number}：{reason}", kind, (bundle.number,)))
                blocked = True
                break
            layer, layer_reason = classify_file_for_mode(normalized, frozen=frozen, macos_bundle=macos_bundle)
            if layer == "unsupported":
                conflicts.append(FileConflict(normalized, f"PR #{bundle.number}：{layer_reason}", "unsupported", (bundle.number,)))
                blocked = True
                break
            normalized_paths.append(normalized)
            if p == change.filename:
                primary_layer = layer

        if blocked:
            continue

        if primary_layer == "skip":
            skipped.append(normalized_paths[0])
            continue

        if not frozen and normalized_paths[0].casefold() in _DEPENDENCY_FILES:
            warnings.append(
                f"PR #{bundle.number} 修改了依赖文件 {normalized_paths[0]}，融合后如启动报错请同步环境依赖。"
            )

        normalized_change = PRFileChange(
            filename=normalized_paths[0],
            status=change.status,
            patch=change.patch,
            previous_filename=normalized_paths[1] if len(normalized_paths) > 1 else None,
            additions=change.additions,
            deletions=change.deletions,
            is_binary=change.is_binary,
            head_bytes=change.head_bytes,
            base_blob_sha=change.base_blob_sha,
            head_blob_sha=change.head_blob_sha,
            head_text=change.head_text,
            raw_url=change.raw_url,
            note=change.note,
        )
        active.append((normalized_change, primary_layer))

    return active, conflicts, skipped, warnings


def _check_pair_commutativity(
    pr_a: int,
    changes_a: list[PRFileChange],
    pr_b: int,
    changes_b: list[PRFileChange],
    base_reader: BaseReader,
) -> list[FileConflict]:
    """对两个 PR 的交集文件做双向顺序一致性校验（Base+A+B 与 Base+B+A）。"""
    paths_a = {p for ch in changes_a for p in _touched_paths(ch)}
    paths_b = {p for ch in changes_b for p in _touched_paths(ch)}
    overlap = sorted(paths_a & paths_b)
    if not overlap:
        return []

    conflicts: list[FileConflict] = []
    relevant_a = [ch for ch in changes_a if _touched_paths(ch) & set(overlap)]
    relevant_b = [ch for ch in changes_b if _touched_paths(ch) & set(overlap)]

    # 二进制 / 删除 / 重命名碰撞单独检查最终意图是否完全一致
    def _apply_seq(seq: list[PRFileChange]) -> tuple[dict[str, bytes | None], str | None, str]:
        state: dict[str, bytes | None] = {}
        for ch in seq:
            ok, err = _apply_change_to_state(ch, state, base_reader)
            if not ok:
                return state, ch.filename, err
        return state, None, ""

    state_ab, fail_ab_file, fail_ab_err = _apply_seq(relevant_a + relevant_b)
    state_ba, fail_ba_file, fail_ba_err = _apply_seq(relevant_b + relevant_a)

    if fail_ab_file is not None or fail_ba_file is not None:
        conflict_file = fail_ab_file or fail_ba_file or overlap[0]
        detail = fail_ab_err or fail_ba_err
        conflicts.append(FileConflict(
            filename=conflict_file,
            reason=f"PR #{pr_a} 与 PR #{pr_b} 同时修改了 {conflict_file} 且无法自动合并（{detail}）",
            kind="pr_conflict",
            pr_numbers=(pr_a, pr_b),
        ))
        return conflicts

    all_keys = sorted(set(state_ab) | set(state_ba))
    for key in all_keys:
        if state_ab.get(key) != state_ba.get(key):
            conflicts.append(FileConflict(
                filename=key,
                reason=f"PR #{pr_a} 与 PR #{pr_b} 对 {key} 的修改存在顺序冲突，合并结果不一致",
                kind="pr_conflict",
                pr_numbers=(pr_a, pr_b),
            ))

    return conflicts


def _resolve_head_bytes(
    bundle: PRPatchBundle,
    change: PRFileChange,
    head_reader: HeadReader | None,
) -> bytes | None:
    if change.head_bytes is not None:
        return change.head_bytes
    if change.head_text is not None:
        return change.head_text.encode("utf-8")
    if head_reader is not None:
        return head_reader(bundle, change)
    return None


def _finalize_plan(
    ordered: list[PRPatchBundle],
    final_state: dict[str, bytes | None],
    renames: dict[str, str],
    layer_by_file: dict[str, TargetLayer],
    base_reader: BaseReader,
    conflicts: list[FileConflict],
    risks: list[MergeRiskNotice],
    warnings: list[str],
    skipped_files: list[str],
    touched_by_pr: dict[int, tuple[str, ...]],
) -> MergePlanResult:
    selected_prs = tuple(b.number for b in ordered)
    actions: list[MergedFileAction] = []
    for path in sorted(final_state):
        content = final_state[path]
        base_exists = base_reader(path) is not None
        layer = layer_by_file.get(path, "workspace")
        if content is None:
            if base_exists:
                actions.append(MergedFileAction(
                    filename=path,
                    action="remove",
                    content=None,
                    target_layer=layer,
                ))
            continue

        syntax_error = _validate_merged_content(path, content)
        if syntax_error:
            conflicts.append(FileConflict(
                filename=path,
                reason=f"融合后的 {path} {syntax_error}",
                kind="syntax_error",
                pr_numbers=selected_prs,
            ))
            continue

        if path in renames:
            actions.append(MergedFileAction(
                filename=path,
                action="rename",
                content=content,
                previous_filename=renames[path],
                target_layer=layer,
            ))
        elif base_exists:
            actions.append(MergedFileAction(
                filename=path,
                action="modify",
                content=content,
                target_layer=layer,
            ))
        else:
            actions.append(MergedFileAction(
                filename=path,
                action="add",
                content=content,
                target_layer=layer,
            ))

    return MergePlanResult(
        ok=not conflicts,
        selected_prs=selected_prs,
        conflicts=conflicts,
        risks=risks,
        warnings=warnings,
        skipped_files=skipped_files,
        actions=[] if conflicts else actions,
        touched_by_pr=touched_by_pr,
    )


def plan_pr_merge(
    bundles: list[PRPatchBundle],
    base_reader: BaseReader,
    *,
    frozen: bool = False,
    macos_bundle: bool = False,
    conflict_policy: Literal["prefer_pr", "strict"] = "prefer_pr",
    head_reader: HeadReader | None = None,
) -> MergePlanResult:
    """PR 融合规划器。

    - conflict_policy="prefer_pr"（默认）：保留安全/模式/语法校验，移除阻塞式冲突检测；
      优先无损应用补丁，若与正式版或前序 PR 冲突，则拉取 PR 完整文件覆盖并记录 MergeRiskNotice。
    - conflict_policy="strict"：严格三阶段冲突检测，任何基准或两两冲突都会阻塞融合。
    """
    ordered = sorted(bundles, key=lambda b: b.number)
    selected_prs = tuple(b.number for b in ordered)
    if not ordered:
        return MergePlanResult(ok=False, selected_prs=(), conflicts=[
            FileConflict("", "未选择任何 PR", "base_conflict", ())
        ])

    conflicts: list[FileConflict] = []
    risks: list[MergeRiskNotice] = []
    warnings: list[str] = []
    skipped_files: list[str] = []
    active_by_pr: dict[int, list[PRFileChange]] = {}
    layer_by_file: dict[str, TargetLayer] = {}
    touched_by_pr: dict[int, tuple[str, ...]] = {}

    if conflict_policy == "prefer_pr":
        final_state: dict[str, bytes | None] = {}
        renames: dict[str, str] = {}
        last_pr_by_file: dict[str, int] = {}

        for bundle in ordered:
            if not bundle.files:
                warnings.append(f"PR #{bundle.number} 没有检测到文件变更。")
            active, pr_conflicts, pr_skipped, pr_warnings = _filter_bundle_files(
                bundle, frozen=frozen, macos_bundle=macos_bundle
            )
            conflicts.extend(pr_conflicts)
            skipped_files.extend(pr_skipped)
            warnings.extend(pr_warnings)

            pr_touched: list[str] = []
            for change, layer in active:
                layer_by_file[change.filename] = layer
                if change.previous_filename:
                    layer_by_file[change.previous_filename] = layer
                pr_touched.append(change.filename)

                ok, err = _apply_change_to_state(change, final_state, base_reader)
                if ok:
                    if change.status.lower() == "renamed" and change.previous_filename:
                        renames[change.filename] = change.previous_filename
                        last_pr_by_file[change.previous_filename] = bundle.number
                    last_pr_by_file[change.filename] = bundle.number
                    continue

                prev_pr = last_pr_by_file.get(change.filename)
                if prev_pr is None and change.previous_filename:
                    prev_pr = last_pr_by_file.get(change.previous_filename)

                status = change.status.lower()
                if status == "removed":
                    final_state[change.filename] = None
                    last_pr_by_file[change.filename] = bundle.number
                    if prev_pr is not None and prev_pr != bundle.number:
                        risks.append(MergeRiskNotice(
                            filename=change.filename,
                            kind="delete_override",
                            pr_numbers=(prev_pr, bundle.number),
                            reason=(
                                f"PR #{prev_pr} 与 PR #{bundle.number} 同时涉及 {change.filename}，"
                                f"已以 PR #{bundle.number} 为准删除该文件。"
                            ),
                        ))
                    else:
                        risks.append(MergeRiskNotice(
                            filename=change.filename,
                            kind="delete_override",
                            pr_numbers=(bundle.number,),
                            reason=(
                                f"当前正式版中的 {change.filename} 与补丁存在差异，"
                                f"已以 PR #{bundle.number} 为准强制删除该文件。"
                            ),
                        ))
                    continue

                head_bytes = _resolve_head_bytes(bundle, change, head_reader)
                if head_bytes is None:
                    conflicts.append(FileConflict(
                        filename=change.filename,
                        reason=f"PR #{bundle.number} 存在冲突且无法拉取完整文件以覆盖：{err}",
                        kind="base_conflict" if prev_pr is None else "pr_conflict",
                        pr_numbers=(bundle.number,) if prev_pr is None else (prev_pr, bundle.number),
                    ))
                    continue

                if status == "renamed" and change.previous_filename:
                    final_state[change.previous_filename] = None
                    renames[change.filename] = change.previous_filename
                    last_pr_by_file[change.previous_filename] = bundle.number

                final_state[change.filename] = head_bytes
                last_pr_by_file[change.filename] = bundle.number
                if prev_pr is not None and prev_pr != bundle.number:
                    risks.append(MergeRiskNotice(
                        filename=change.filename,
                        kind="override_pr",
                        pr_numbers=(prev_pr, bundle.number),
                        reason=(
                            f"PR #{prev_pr} 与 PR #{bundle.number} 修改了同一文件的冲突区域，"
                            f"已以 PR #{bundle.number} 的版本为准覆盖，PR #{prev_pr} 对该文件的改动可能不会保留。"
                        ),
                    ))
                else:
                    risks.append(MergeRiskNotice(
                        filename=change.filename,
                        kind="override_base",
                        pr_numbers=(bundle.number,),
                        reason=(
                            f"与当前正式版存在差异，已以 PR #{bundle.number} 的完整文件版本为准覆盖"
                            "（可能带入该文件自正式版以来的其他变更，存在兼容性风险）。"
                        ),
                    ))

            touched_by_pr[bundle.number] = tuple(dict.fromkeys(pr_touched))

        skipped_files = list(dict.fromkeys(skipped_files))
        if conflicts:
            return MergePlanResult(
                ok=False,
                selected_prs=selected_prs,
                conflicts=conflicts,
                risks=risks,
                warnings=warnings,
                skipped_files=skipped_files,
                actions=[],
                touched_by_pr=touched_by_pr,
            )
        return _finalize_plan(
            ordered, final_state, renames, layer_by_file, base_reader,
            conflicts, risks, warnings, skipped_files, touched_by_pr,
        )

    # ── strict 模式：三阶段严格冲突检测 ──
    for bundle in ordered:
        if not bundle.files:
            warnings.append(f"PR #{bundle.number} 没有检测到文件变更。")
        active, pr_conflicts, pr_skipped, pr_warnings = _filter_bundle_files(
            bundle, frozen=frozen, macos_bundle=macos_bundle
        )
        conflicts.extend(pr_conflicts)
        skipped_files.extend(pr_skipped)
        warnings.extend(pr_warnings)

        valid_changes: list[PRFileChange] = []
        pr_state: dict[str, bytes | None] = {}
        pr_touched: list[str] = []
        for change, layer in active:
            layer_by_file[change.filename] = layer
            if change.previous_filename:
                layer_by_file[change.previous_filename] = layer
            ok, err = _apply_change_to_state(change, pr_state, base_reader)
            if not ok:
                conflicts.append(FileConflict(
                    filename=change.filename,
                    reason=f"PR #{bundle.number} 与当前版本冲突：{err}",
                    kind="base_conflict",
                    pr_numbers=(bundle.number,),
                ))
            else:
                valid_changes.append(change)
                pr_touched.append(change.filename)
        active_by_pr[bundle.number] = valid_changes
        touched_by_pr[bundle.number] = tuple(dict.fromkeys(pr_touched))

    skipped_files = list(dict.fromkeys(skipped_files))

    if len(ordered) >= 2:
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                num_a = ordered[i].number
                num_b = ordered[j].number
                pair_conflicts = _check_pair_commutativity(
                    num_a,
                    active_by_pr.get(num_a, []),
                    num_b,
                    active_by_pr.get(num_b, []),
                    base_reader,
                )
                conflicts.extend(pair_conflicts)

    if conflicts:
        return MergePlanResult(
            ok=False,
            selected_prs=selected_prs,
            conflicts=conflicts,
            risks=risks,
            warnings=warnings,
            skipped_files=skipped_files,
            actions=[],
            touched_by_pr=touched_by_pr,
        )

    final_state = {}
    renames = {}
    for bundle in ordered:
        for change in active_by_pr.get(bundle.number, []):
            ok, err = _apply_change_to_state(change, final_state, base_reader)
            if not ok:
                conflicts.append(FileConflict(
                    filename=change.filename,
                    reason=f"融合 PR #{bundle.number} 时发生冲突：{err}",
                    kind="pr_conflict",
                    pr_numbers=selected_prs,
                ))
            elif change.status.lower() == "renamed" and change.previous_filename:
                renames[change.filename] = change.previous_filename

    if conflicts:
        return MergePlanResult(
            ok=False,
            selected_prs=selected_prs,
            conflicts=conflicts,
            risks=risks,
            warnings=warnings,
            skipped_files=skipped_files,
            actions=[],
            touched_by_pr=touched_by_pr,
        )

    return _finalize_plan(
        ordered, final_state, renames, layer_by_file, base_reader,
        conflicts, risks, warnings, skipped_files, touched_by_pr,
    )
