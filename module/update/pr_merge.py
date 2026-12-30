"""GitHub Open PR 客户端与事务级融合/回滚管理器。

不导入 PySide6 / qfluentwidgets，供 GUI 对话框、命令行或测试复用。
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

import requests

from module.logger import log
from module.update.capabilities import is_macos_bundle_update_supported
from module.update.download_proxy import get_update_download_requests_proxies
from module.update.pr_overlay import OVERLAY_DIR_NAME, STATE_FILE_NAME
from module.update.pr_patcher import (
    MergePlanResult,
    MergedFileAction,
    PRFileChange,
    PRPatchBundle,
    plan_pr_merge,
    validate_repo_relative_path,
)
from module.update.version_check import (
    GITHUB_API_BASE,
    GITHUB_API_BASES,
    GITHUB_REPO,
    get_github_api_auth_headers,
    get_local_version,
)
from utils import paths

_PR_URL_RE = re.compile(
    rf"https?://github\.com/{re.escape(GITHUB_REPO)}/pull/(\d+)(?:/|\?|#|$)",
    re.IGNORECASE,
)
_PR_NUMBER_RE = re.compile(r"^#?(\d+)$")

_MAX_PR_FILES = 300
_RAW_BASES = (
    f"https://raw.githubusercontent.com/{GITHUB_REPO}",
    f"https://github.kotori.top/https://raw.githubusercontent.com/{GITHUB_REPO}",
)
_TEXT_EXTENSIONS = frozenset({
    ".py", ".pyi", ".md", ".txt", ".json", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".xml", ".html", ".css", ".js", ".ts", ".sh",
    ".bat", ".cmd", ".ps1", ".spec", ".po", ".pot", ".csv",
})


class PRMergeError(RuntimeError):
    """PR 拉取、校验、应用或回滚流程异常。"""


class PRMergeCancelledError(PRMergeError):
    """用户取消了当前 PR 操作。"""


class PRRollbackModifiedError(PRMergeError):
    """回滚时检测到已应用文件在本地被手动修改过。"""

    def __init__(self, message: str, modified_files: list[str]):
        super().__init__(message)
        self.modified_files = modified_files


@dataclass(frozen=True)
class PRSummary:
    number: int
    title: str
    author: str
    state: str
    draft: bool
    updated_at: str
    head_sha: str
    base_ref: str
    html_url: str
    body: str = ""
    labels: tuple[str, ...] = ()
    base_sha: str = ""
    head_repo: str = ""


@dataclass(frozen=True)
class AppliedFileRecord:
    filename: str
    action: str  # "add" | "modify" | "remove" | "rename"
    target_layer: str  # "workspace" | "overlay" | "asset"
    had_original: bool = False
    backup_relpath: str = ""
    applied_sha256: str = ""


@dataclass
class PRMergeState:
    active: bool
    mode: str  # "workspace" | "overlay"
    base_version: str
    applied_at: str
    prs: list[dict] = field(default_factory=list)
    files: list[AppliedFileRecord] = field(default_factory=list)
    removed_modules: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    disabled_reason: str = ""
    disabled_at_version: str = ""

    @property
    def pr_numbers(self) -> list[int]:
        return [int(item["number"]) for item in self.prs if "number" in item]

    def is_version_outdated(self, current_version: str | None = None) -> bool:
        current = (get_local_version() if current_version is None else current_version).strip()
        if not self.active or not current or not self.base_version:
            return False
        return current != self.base_version

    def to_dict(self) -> dict:
        return {
            "active": self.active,
            "mode": self.mode,
            "base_version": self.base_version,
            "applied_at": self.applied_at,
            "prs": self.prs,
            "files": [
                {
                    "filename": f.filename,
                    "action": f.action,
                    "target_layer": f.target_layer,
                    "had_original": f.had_original,
                    "backup_relpath": f.backup_relpath,
                    "applied_sha256": f.applied_sha256,
                }
                for f in self.files
            ],
            "removed_modules": self.removed_modules,
            "skipped_files": self.skipped_files,
            "disabled_reason": self.disabled_reason,
            "disabled_at_version": self.disabled_at_version,
        }

    @classmethod
    def from_dict(cls, data: dict) -> PRMergeState:
        files = [
            AppliedFileRecord(
                filename=str(item.get("filename") or ""),
                action=str(item.get("action") or "modify"),
                target_layer=str(item.get("target_layer") or "workspace"),
                had_original=bool(item.get("had_original", False)),
                backup_relpath=str(item.get("backup_relpath") or ""),
                applied_sha256=str(item.get("applied_sha256") or ""),
            )
            for item in (data.get("files") or [])
            if isinstance(item, dict) and item.get("filename")
        ]
        return cls(
            active=bool(data.get("active", False)),
            mode=str(data.get("mode") or "workspace"),
            base_version=str(data.get("base_version") or ""),
            applied_at=str(data.get("applied_at") or ""),
            prs=list(data.get("prs") or []),
            files=files,
            removed_modules=list(data.get("removed_modules") or []),
            skipped_files=list(data.get("skipped_files") or []),
            disabled_reason=str(data.get("disabled_reason") or ""),
            disabled_at_version=str(data.get("disabled_at_version") or ""),
        )


@dataclass(frozen=True)
class RollbackResult:
    restored_count: int
    removed_count: int
    overlay_cleared: bool


def parse_pr_reference(text: str) -> int | None:
    """解析 PR 编号或 GitHub PR 链接，支持 `1750`、`#1750` 和完整 PR URL。"""
    raw = (text or "").strip()
    if not raw:
        return None
    m_num = _PR_NUMBER_RE.match(raw)
    if m_num:
        value = int(m_num.group(1))
        return value if value > 0 else None
    m_url = _PR_URL_RE.search(raw)
    if m_url:
        value = int(m_url.group(1))
        return value if value > 0 else None
    return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _is_official_github_api_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc.lower() == "api.github.com"


def _looks_binary_filename(filename: str) -> bool:
    ext = Path(filename).suffix.lower()
    if ext in _TEXT_EXTENSIONS:
        return False
    return bool(ext)


def _format_http_error(status_code: int, resp_text: str = "") -> str:
    if status_code == 403 and "rate limit" in resp_text.lower():
        return (
            "GitHub API 请求次数已达上限（未登录每小时 60 次）。"
            "请在「设置 → 更新 → GitHub Token」中填写个人 Token 后重试。"
        )
    if status_code == 403:
        return "GitHub API 访问被拒绝（HTTP 403）。可能是触发限流，可在「设置 → 更新 → GitHub Token」填写 Token 后重试。"
    if status_code == 404:
        return "未找到对应的 PR 或资源（HTTP 404）。"
    if status_code == 401:
        return "GitHub Token 无效或已过期，请检查「设置 → 更新 → GitHub Token」。"
    return f"GitHub API 请求失败（HTTP {status_code}），请检查网络或代理设置后重试。"


def _module_name_from_py_path(rel_path: str) -> str | None:
    normalized = rel_path.replace("\\", "/")
    if not normalized.endswith(".py"):
        return None
    parts = normalized.split("/")
    if not parts or parts[0] not in ("app", "module", "tasks", "utils"):
        return None
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    if not parts:
        return None
    return ".".join(parts)


class GitHubPRClient:
    """GitHub PR 列表与补丁拉取客户端，复用项目代理与 Token 配置。"""

    def __init__(
        self,
        *,
        http=requests,
        timeout: int = 15,
        cache_dir: str | Path | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.http = http
        self.timeout = timeout
        self.cache_dir = Path(cache_dir) if cache_dir is not None else Path(paths.pr_patches_dir()) / "base_cache"
        self.cancel_check = cancel_check
        self._bundle_cache: dict[tuple[int, str], PRPatchBundle] = {}
        self._base_cache: dict[tuple[str, str], bytes | None] = {}
        self._head_cache: dict[tuple[int, str, str], bytes | None] = {}
        self._pr_cache: dict[int, PRSummary] = {}

    def _check_cancelled(self) -> None:
        if self.cancel_check and self.cancel_check():
            raise PRMergeCancelledError("已取消操作")

    def _request_api_json(self, api_path: str, params: dict | None = None):
        """请求 GitHub REST API（官方站可带 Token；镜像站绝不发送 Token）。"""
        self._check_cancelled()
        proxies = get_update_download_requests_proxies()
        auth_headers = get_github_api_auth_headers()
        last_error: Exception | None = None
        last_status: int | None = None
        last_text = ""

        for base in GITHUB_API_BASES:
            self._check_cancelled()
            url = f"{base}{api_path}"
            headers = {"Accept": "application/vnd.github+json"}
            kwargs: dict = {"timeout": self.timeout, "proxies": proxies, "params": params}
            if auth_headers and base == GITHUB_API_BASE and _is_official_github_api_url(url):
                headers.update(auth_headers)
                kwargs["allow_redirects"] = False
            kwargs["headers"] = headers

            try:
                resp = self.http.get(url, **kwargs)
            except Exception as exc:
                last_error = exc
                log.warning(f"PR API 请求异常: {url}: {type(exc).__name__}: {exc}")
                continue

            if resp.status_code == 200:
                try:
                    return resp.json()
                except Exception as exc:
                    last_error = exc
                    continue

            last_status = resp.status_code
            last_text = getattr(resp, "text", "") or ""
            # 401/404 对镜像站意义一致，直接抛出避免多余等待
            if resp.status_code in (401, 404):
                raise PRMergeError(_format_http_error(resp.status_code, last_text))
            if resp.status_code == 403 and base != GITHUB_API_BASES[-1]:
                log.warning(f"PR API 返回 403，尝试备用镜像: {base}")
                continue

        if last_status is not None:
            raise PRMergeError(_format_http_error(last_status, last_text))
        raise PRMergeError(f"无法连接 GitHub API：{last_error or '网络超时或代理不可用'}")

    def _request_raw_bytes(self, rel_path: str, ref: str, *, allow_not_found: bool = False) -> bytes | None:
        self._check_cancelled()
        proxies = get_update_download_requests_proxies()
        quoted_ref = quote(ref, safe="")
        quoted_path = "/".join(quote(part, safe="") for part in rel_path.split("/"))
        last_error: Exception | None = None

        for base in _RAW_BASES:
            self._check_cancelled()
            url = f"{base}/{quoted_ref}/{quoted_path}"
            try:
                resp = self.http.get(url, timeout=self.timeout, proxies=proxies)
            except Exception as exc:
                last_error = exc
                continue
            if resp.status_code == 200:
                return resp.content
            if resp.status_code == 404 and allow_not_found:
                return None

        # 回退到 GitHub Contents API
        try:
            data = self._request_api_json(f"/contents/{quoted_path}", params={"ref": ref})
        except PRMergeError as exc:
            if allow_not_found and "404" in str(exc):
                return None
            if last_error:
                raise PRMergeError(f"无法读取文件 {rel_path}（{ref}）：{exc}") from last_error
            raise

        if isinstance(data, dict) and data.get("encoding") == "base64" and isinstance(data.get("content"), str):
            return base64.b64decode(data["content"])
        if allow_not_found:
            return None
        raise PRMergeError(f"无法解析文件内容：{rel_path}（{ref}）")

    @staticmethod
    def _parse_pr_summary(item: dict) -> PRSummary:
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        head_repo_obj = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        base = item.get("base") if isinstance(item.get("base"), dict) else {}
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        raw_labels = item.get("labels") if isinstance(item.get("labels"), list) else []
        labels = tuple(
            str(lbl.get("name")) for lbl in raw_labels
            if isinstance(lbl, dict) and lbl.get("name")
        )
        return PRSummary(
            number=int(item["number"]),
            title=str(item.get("title") or "").strip(),
            author=str(user.get("login") or "unknown"),
            state=str(item.get("state") or "open").lower(),
            draft=bool(item.get("draft", False)),
            updated_at=str(item.get("updated_at") or ""),
            head_sha=str(head.get("sha") or ""),
            base_ref=str(base.get("ref") or "main"),
            base_sha=str(base.get("sha") or ""),
            head_repo=str(head_repo_obj.get("full_name") or ""),
            html_url=str(item.get("html_url") or f"https://github.com/{GITHUB_REPO}/pull/{item['number']}"),
            body=str(item.get("body") or ""),
            labels=labels,
        )

    def list_open_prs(self, *, page: int = 1, per_page: int = 50) -> list[PRSummary]:
        """拉取 Open PR 列表（单次 API 请求，不预拉文件 diff）。"""
        data = self._request_api_json(
            "/pulls",
            params={"state": "open", "sort": "updated", "direction": "desc", "per_page": per_page, "page": page},
        )
        if not isinstance(data, list):
            raise PRMergeError("GitHub API 返回的 PR 列表格式异常。")
        summaries: list[PRSummary] = []
        for item in data:
            if not isinstance(item, dict) or "number" not in item:
                continue
            pr = self._parse_pr_summary(item)
            self._pr_cache[pr.number] = pr
            summaries.append(pr)
        return summaries

    def get_pr(self, number: int) -> PRSummary:
        """按编号查询单个 PR 详情。"""
        data = self._request_api_json(f"/pulls/{int(number)}")
        if not isinstance(data, dict) or "number" not in data:
            raise PRMergeError(f"未找到 PR #{number} 的有效信息。")
        pr = self._parse_pr_summary(data)
        self._pr_cache[pr.number] = pr
        return pr

    def _get_blob_sha(self, rel_path: str, ref: str) -> str | None:
        if not ref:
            return None
        quoted_path = "/".join(quote(part, safe="") for part in rel_path.split("/"))
        try:
            data = self._request_api_json(f"/contents/{quoted_path}", params={"ref": ref})
        except PRMergeError:
            return None
        if isinstance(data, dict) and isinstance(data.get("sha"), str):
            return data["sha"]
        return None

    def get_pr_bundle(self, pr: PRSummary) -> PRPatchBundle:
        """拉取指定 PR 的全部文件变更及补丁内容（按 (number, head_sha) 缓存）。"""
        cache_key = (pr.number, pr.head_sha)
        if pr.head_sha and cache_key in self._bundle_cache:
            return self._bundle_cache[cache_key]

        raw_files: list[dict] = []
        page = 1
        while len(raw_files) < _MAX_PR_FILES:
            self._check_cancelled()
            chunk = self._request_api_json(
                f"/pulls/{pr.number}/files",
                params={"per_page": 100, "page": page},
            )
            if not isinstance(chunk, list) or not chunk:
                break
            raw_files.extend(item for item in chunk if isinstance(item, dict))
            if len(chunk) < 100:
                break
            page += 1

        changes: list[PRFileChange] = []
        for item in raw_files[:_MAX_PR_FILES]:
            self._check_cancelled()
            filename = str(item.get("filename") or "")
            status = str(item.get("status") or "modified").lower()
            previous = str(item.get("previous_filename")) if item.get("previous_filename") else None
            patch = item.get("patch") if isinstance(item.get("patch"), str) else None
            additions = int(item.get("additions") or 0)
            deletions = int(item.get("deletions") or 0)
            head_sha_blob = str(item.get("sha") or "") or None
            raw_url = str(item.get("raw_url") or "")
            is_binary = (patch is None and _looks_binary_filename(filename))
            head_bytes: bytes | None = None
            head_text: str | None = None
            base_blob_sha: str | None = None

            if patch is None and status != "removed":
                if is_binary:
                    if pr.head_sha:
                        head_bytes = self._request_raw_bytes(filename, pr.head_sha, allow_not_found=True)
                    if status != "added" and pr.base_sha:
                        base_path = previous or filename
                        base_blob_sha = self._get_blob_sha(base_path, pr.base_sha)
                else:
                    # 大文本文件或 GitHub 省略 patch 的文件：拉取 head / base 文本并生成 unified diff
                    if pr.head_sha:
                        raw_head = self._request_raw_bytes(filename, pr.head_sha, allow_not_found=True)
                        if raw_head is not None:
                            try:
                                head_text = raw_head.decode("utf-8")
                            except UnicodeDecodeError:
                                is_binary = True
                                head_bytes = raw_head
                                if status != "added" and pr.base_sha:
                                    base_blob_sha = self._get_blob_sha(previous or filename, pr.base_sha)
                    if not is_binary and head_text is not None and status in ("modified", "renamed") and pr.base_sha:
                        base_path = previous or filename
                        raw_base = self._request_raw_bytes(base_path, pr.base_sha, allow_not_found=True)
                        if raw_base is not None:
                            try:
                                base_text = raw_base.decode("utf-8")
                                diff_lines = list(difflib.unified_diff(
                                    base_text.splitlines(keepends=True),
                                    head_text.splitlines(keepends=True),
                                    fromfile=f"a/{base_path}",
                                    tofile=f"b/{filename}",
                                ))
                                patch = "".join(diff_lines)
                            except UnicodeDecodeError:
                                is_binary = True
                                head_bytes = head_text.encode("utf-8")
                                head_text = None
            elif status == "removed" and patch is None and pr.base_sha:
                base_blob_sha = self._get_blob_sha(filename, pr.base_sha)

            changes.append(PRFileChange(
                filename=filename,
                status=status,
                patch=patch,
                previous_filename=previous,
                additions=additions,
                deletions=deletions,
                is_binary=is_binary,
                head_bytes=head_bytes,
                base_blob_sha=base_blob_sha,
                head_blob_sha=head_sha_blob,
                head_text=head_text,
                raw_url=raw_url,
            ))

        bundle = PRPatchBundle(
            number=pr.number,
            title=pr.title,
            head_sha=pr.head_sha,
            base_ref=pr.base_ref,
            files=tuple(changes),
            html_url=pr.html_url,
            head_repo=pr.head_repo,
        )
        if pr.head_sha:
            self._bundle_cache[cache_key] = bundle
        return bundle

    def fetch_pr_head_file(self, bundle: PRPatchBundle, change: PRFileChange) -> bytes | None:
        """拉取 PR head 分支中某文件的完整内容（兼容 Fork PR，支持 blob SHA 回退）。"""
        if change.head_bytes is not None:
            return change.head_bytes
        if change.head_text is not None:
            return change.head_text.encode("utf-8")

        cache_key = (bundle.number, bundle.head_sha, change.filename)
        if cache_key in self._head_cache:
            return self._head_cache[cache_key]

        proxies = get_update_download_requests_proxies()
        candidate_urls: list[str] = []
        if change.raw_url:
            candidate_urls.append(change.raw_url)
            if change.raw_url.startswith("https://"):
                candidate_urls.append(f"https://github.kotori.top/{change.raw_url}")
        if bundle.head_sha:
            repo = bundle.head_repo or GITHUB_REPO
            quoted_sha = quote(bundle.head_sha, safe="")
            quoted_path = "/".join(quote(part, safe="") for part in change.filename.split("/"))
            direct = f"https://raw.githubusercontent.com/{repo}/{quoted_sha}/{quoted_path}"
            candidate_urls.append(direct)
            candidate_urls.append(f"https://github.kotori.top/{direct}")

        for url in dict.fromkeys(candidate_urls):
            self._check_cancelled()
            try:
                resp = self.http.get(url, timeout=self.timeout, proxies=proxies)
            except Exception as exc:
                log.warning(f"拉取 PR head 文件失败: {url}: {type(exc).__name__}: {exc}")
                continue
            if resp.status_code == 200:
                data = resp.content
                self._head_cache[cache_key] = data
                return data

        # 回退到主仓库 git blob API（Fork 删除后 PR 对象仍保留在主仓库对象库）
        if change.head_blob_sha:
            try:
                blob = self._request_api_json(f"/git/blobs/{quote(change.head_blob_sha, safe='')}")
                if isinstance(blob, dict) and blob.get("encoding") == "base64" and isinstance(blob.get("content"), str):
                    data = base64.b64decode(blob["content"])
                    self._head_cache[cache_key] = data
                    return data
            except PRMergeError as exc:
                log.warning(f"通过 blob API 读取 PR 文件失败: {change.filename}: {exc}")

        self._head_cache[cache_key] = None
        return None

    def fetch_base_file_at_ref(self, rel_path: str, ref: str) -> bytes | None:
        """读取指定版本 ref 下的原版文件内容（用于打包版获取 1.0 .py 源码基准，带本地缓存）。"""
        ok, _, normalized = validate_repo_relative_path(rel_path)
        if not ok or not ref:
            return None
        key = (ref, normalized)
        if key in self._base_cache:
            return self._base_cache[key]

        cached_file = self.cache_dir / ref / Path(normalized)
        if cached_file.is_file():
            data = cached_file.read_bytes()
            self._base_cache[key] = data
            return data

        data = self._request_raw_bytes(normalized, ref, allow_not_found=True)
        self._base_cache[key] = data
        if data is not None:
            try:
                cached_file.parent.mkdir(parents=True, exist_ok=True)
                cached_file.write_bytes(data)
            except OSError:
                pass
        return data


def _remove_empty_parents(path: Path, stop_at: Path) -> None:
    stop_resolved = stop_at.resolve()
    current = path.parent
    while current != current.parent:
        try:
            if current.resolve() == stop_resolved or not current.resolve().is_relative_to(stop_resolved):
                break
            current.rmdir()
        except OSError:
            break
        current = current.parent


class PRMergeManager:
    """管理 PR 融合预检、事务应用、状态持久化与完整回滚。"""

    def __init__(
        self,
        *,
        install_dir: str | Path | None = None,
        patches_dir: str | Path | None = None,
        frozen: bool | None = None,
        macos_bundle: bool | None = None,
        local_version: str | None = None,
    ):
        self.install_dir = Path(install_dir) if install_dir is not None else paths.resource_dir()
        self.patches_dir = Path(patches_dir) if patches_dir is not None else Path(paths.pr_patches_dir())
        self.frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
        self.macos_bundle = (
            is_macos_bundle_update_supported() if macos_bundle is None else bool(macos_bundle)
        )
        self._local_version_override = local_version

    @property
    def state_path(self) -> Path:
        return self.patches_dir / STATE_FILE_NAME

    @property
    def backup_dir(self) -> Path:
        return self.patches_dir / "backup"

    @property
    def overlay_dir(self) -> Path:
        return self.patches_dir / OVERLAY_DIR_NAME

    def local_version(self) -> str:
        if self._local_version_override is not None:
            return self._local_version_override.strip()
        try:
            version_file = self.install_dir / "assets" / "config" / "version.txt"
            if version_file.is_file():
                return version_file.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        return get_local_version()

    def get_state(self) -> PRMergeState | None:
        if not self.state_path.is_file():
            return None
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return PRMergeState.from_dict(data)

    def _write_state(self, state: PRMergeState) -> None:
        self.patches_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.state_path)

    def _build_base_reader(self, client: GitHubPRClient | None = None):
        """构造干净的 1.0 原版文件读取器。

        若当前已有激活的融合记录，优先从 backup/ 读取真正的 1.0 原版字节，
        并将上次 PR 新增的文件视为在 1.0 中不存在。
        """
        state = self.get_state()
        record_by_file: dict[str, AppliedFileRecord] = {}
        if state and state.active and not state.is_version_outdated(self.local_version()):
            for rec in state.files:
                if rec.target_layer in ("workspace", "asset"):
                    record_by_file[rec.filename] = rec

        version_ref = self.local_version()

        def _reader(rel_path: str) -> bytes | None:
            rec = record_by_file.get(rel_path)
            if rec is not None:
                if not rec.had_original:
                    return None
                backup_file = self.backup_dir / rec.backup_relpath
                if backup_file.is_file():
                    return backup_file.read_bytes()
                return None

            is_py_overlay = (
                self.frozen
                and rel_path.lower().endswith(".py")
                and rel_path.split("/")[0].lower() in ("app", "module", "tasks", "utils")
            )
            if is_py_overlay:
                if client is None:
                    return None
                return client.fetch_base_file_at_ref(rel_path, version_ref)

            target = self.install_dir / Path(rel_path)
            if target.is_file():
                return target.read_bytes()
            return None

        return _reader

    def preview_merge(
        self,
        bundles: list[PRPatchBundle],
        client: GitHubPRClient | None = None,
        *,
        conflict_policy: str = "prefer_pr",
    ) -> MergePlanResult:
        """在不改动任何本地文件的前提下生成融合计划（默认以 PR 为准并标注风险）。"""
        base_reader = self._build_base_reader(client=client)
        head_reader = client.fetch_pr_head_file if client is not None else None
        return plan_pr_merge(
            bundles,
            base_reader,
            frozen=self.frozen,
            macos_bundle=self.macos_bundle,
            conflict_policy=conflict_policy,
            head_reader=head_reader,
        )

    def _find_locally_modified_files(self, state: PRMergeState) -> list[str]:
        modified: list[str] = []
        for rec in state.files:
            if rec.target_layer not in ("workspace", "asset"):
                continue
            target = self.install_dir / Path(rec.filename)
            if rec.action == "remove":
                if target.exists():
                    modified.append(rec.filename)
                continue
            if not target.is_file():
                modified.append(rec.filename)
                continue
            if rec.applied_sha256 and _sha256_file(target) != rec.applied_sha256:
                modified.append(rec.filename)
        return modified

    def _atomic_write_bytes(self, dest: Path, data: bytes) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".m7a_pr_tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)

    def apply_merge(
        self,
        bundles: list[PRPatchBundle],
        plan: MergePlanResult | None = None,
        client: GitHubPRClient | None = None,
        *,
        force_replace_existing: bool = False,
    ) -> PRMergeState:
        """事务性地应用通过预检的 PR 融合计划；中途异常自动回滚本次写入。"""
        resolved_plan = plan if plan is not None else self.preview_merge(bundles, client=client)
        if not resolved_plan.ok:
            summary = "；".join(c.reason for c in resolved_plan.conflicts[:3])
            raise PRMergeError(f"存在未解决的冲突，无法应用融合：{summary}")

        existing = self.get_state()
        if existing and (existing.active or existing.files):
            if existing.active and not existing.is_version_outdated(self.local_version()):
                self.rollback(force=force_replace_existing)
            else:
                self._clear_patch_artifacts()

        self.patches_dir.mkdir(parents=True, exist_ok=True)
        if self.frozen:
            self.overlay_dir.mkdir(parents=True, exist_ok=True)

        applied_records: list[AppliedFileRecord] = []
        removed_modules: list[str] = []
        written_undo: list[tuple[str, Path, bool, Path | None]] = []

        def _write_action_target(act: MergedFileAction) -> None:
            rel = act.filename
            layer = act.target_layer
            if layer == "overlay":
                dest = self.overlay_dir / Path(rel)
                if act.action == "remove":
                    mod_name = _module_name_from_py_path(rel)
                    if mod_name:
                        removed_modules.append(mod_name)
                    return
                if act.previous_filename:
                    old_mod = _module_name_from_py_path(act.previous_filename)
                    if old_mod:
                        removed_modules.append(old_mod)
                if act.content is None:
                    return
                self._atomic_write_bytes(dest, act.content)
                applied_records.append(AppliedFileRecord(
                    filename=rel,
                    action=act.action,
                    target_layer="overlay",
                    had_original=False,
                    backup_relpath="",
                    applied_sha256=_sha256_bytes(act.content),
                ))
                return

            # workspace 或 asset 层：先备份原文件再事务替换
            dest = self.install_dir / Path(rel)
            had_original = dest.is_file()
            backup_relpath = ""
            backup_path: Path | None = None
            if had_original:
                backup_relpath = rel
                backup_path = self.backup_dir / Path(rel)
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup_path)

            if act.action == "remove":
                if had_original:
                    dest.unlink()
                    _remove_empty_parents(dest, self.install_dir)
                written_undo.append(("remove", dest, had_original, backup_path))
                applied_records.append(AppliedFileRecord(
                    filename=rel,
                    action="remove",
                    target_layer=layer,
                    had_original=had_original,
                    backup_relpath=backup_relpath,
                    applied_sha256="",
                ))
                return

            if act.content is None:
                return
            self._atomic_write_bytes(dest, act.content)
            written_undo.append(("write", dest, had_original, backup_path))
            applied_records.append(AppliedFileRecord(
                filename=rel,
                action=act.action,
                target_layer=layer,
                had_original=had_original,
                backup_relpath=backup_relpath,
                applied_sha256=_sha256_bytes(act.content),
            ))

        try:
            for act in resolved_plan.actions:
                _write_action_target(act)
        except Exception as exc:
            # 事务失败：立即回滚本次已修改的所有文件
            for _, dest, had_original, backup_path in reversed(written_undo):
                try:
                    if had_original and backup_path and backup_path.is_file():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(backup_path, dest)
                    elif not had_original and dest.exists():
                        dest.unlink()
                        _remove_empty_parents(dest, self.install_dir)
                except OSError:
                    pass
            self._clear_patch_artifacts()
            raise PRMergeError(f"应用 PR 融合时写入失败，已自动回滚：{exc}") from exc

        bundle_by_num = {b.number: b for b in bundles}
        pr_entries = [
            {
                "number": num,
                "title": bundle_by_num[num].title if num in bundle_by_num else "",
                "head_sha": bundle_by_num[num].head_sha if num in bundle_by_num else "",
                "html_url": bundle_by_num[num].html_url if num in bundle_by_num else "",
            }
            for num in resolved_plan.selected_prs
        ]
        state = PRMergeState(
            active=True,
            mode="overlay" if self.frozen else "workspace",
            base_version=self.local_version(),
            applied_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            prs=pr_entries,
            files=applied_records,
            removed_modules=sorted(set(removed_modules)),
            skipped_files=list(resolved_plan.skipped_files),
        )
        self._write_state(state)
        return state

    def _clear_patch_artifacts(self) -> bool:
        cleared_overlay = False
        if self.overlay_dir.exists():
            shutil.rmtree(self.overlay_dir, ignore_errors=True)
            cleared_overlay = True
        if self.backup_dir.exists():
            shutil.rmtree(self.backup_dir, ignore_errors=True)
        return cleared_overlay

    def rollback(self, *, force: bool = False) -> RollbackResult:
        """将工作区或打包版 Overlay 完整还原为原版。"""
        state = self.get_state()
        if state is None:
            return RollbackResult(restored_count=0, removed_count=0, overlay_cleared=False)

        if state.active and not state.is_version_outdated(self.local_version()) and not force:
            modified = self._find_locally_modified_files(state)
            if modified:
                preview = "、".join(modified[:3])
                raise PRRollbackModifiedError(
                    f"检测到以下文件在融合后被手动修改：{preview}。继续强制还原将覆盖这些修改。",
                    modified,
                )

        restored_count = 0
        removed_count = 0
        for rec in reversed(state.files):
            if rec.target_layer not in ("workspace", "asset"):
                continue
            dest = self.install_dir / Path(rec.filename)
            if rec.had_original and rec.backup_relpath:
                backup_file = self.backup_dir / Path(rec.backup_relpath)
                if backup_file.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup_file, dest)
                    restored_count += 1
            elif not rec.had_original and dest.is_file():
                dest.unlink()
                _remove_empty_parents(dest, self.install_dir)
                removed_count += 1

        overlay_cleared = self._clear_patch_artifacts()
        state.active = False
        state.files = []
        state.prs = []
        state.removed_modules = []
        state.skipped_files = []
        if self.state_path.exists():
            try:
                self.state_path.unlink()
            except OSError:
                self._write_state(state)

        return RollbackResult(
            restored_count=restored_count,
            removed_count=removed_count,
            overlay_cleared=overlay_cleared,
        )
