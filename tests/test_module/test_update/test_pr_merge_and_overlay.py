"""GitHubPRClient、PRMergeManager 与 pr_overlay 测试。"""
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from module.update import pr_merge, pr_overlay
from module.update.pr_merge import (
    GitHubPRClient,
    PRMergeError,
    PRMergeManager,
    PRRollbackModifiedError,
    PRSummary,
    parse_pr_reference,
)
from module.update.pr_patcher import PRFileChange, PRPatchBundle


class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text="", content=b""):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.content = content

    def json(self):
        return self._json


class TestGitHubPRClient:
    def test_parse_pr_reference(self):
        assert parse_pr_reference("1750") == 1750
        assert parse_pr_reference(" #1750 ") == 1750
        assert parse_pr_reference("https://github.com/moesnow/March7thAssistant/pull/1750") == 1750
        assert parse_pr_reference("https://github.com/moesnow/March7thAssistant/pull/1750/files") == 1750
        assert parse_pr_reference("https://github.com/other/repo/pull/12") is None
        assert parse_pr_reference("abc") is None
        assert parse_pr_reference("0") is None

    def test_token_never_sent_to_mirror_and_fallback_works(self, monkeypatch, tmp_path):
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs.get("headers", {}), kwargs.get("allow_redirects")))
            if url.startswith("https://api.github.com/"):
                return _FakeResp(status_code=403, text="API rate limit exceeded")
            return _FakeResp(status_code=200, json_data=[{
                "number": 123,
                "title": "Fix bug",
                "state": "open",
                "draft": False,
                "updated_at": "2026-12-30T10:00:00Z",
                "head": {"sha": "abc"},
                "base": {"ref": "main", "sha": "def"},
                "user": {"login": "tester"},
                "html_url": "https://github.com/moesnow/March7thAssistant/pull/123",
            }])

        monkeypatch.setattr(pr_merge, "get_github_api_auth_headers", lambda: {"Authorization": "Bearer secret-tok"})
        monkeypatch.setattr(pr_merge, "get_update_download_requests_proxies", lambda: None)
        http = Mock(get=fake_get)
        client = GitHubPRClient(http=http, cache_dir=tmp_path / "cache")

        prs = client.list_open_prs()
        assert len(prs) == 1 and prs[0].number == 123
        assert len(calls) == 2
        assert "Authorization" in calls[0][1]
        assert calls[0][2] is False
        assert "Authorization" not in calls[1][1]

    def test_rate_limit_error_guides_github_token(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pr_merge, "get_github_api_auth_headers", lambda: {})
        monkeypatch.setattr(pr_merge, "get_update_download_requests_proxies", lambda: None)
        http = Mock(get=lambda *a, **kw: _FakeResp(status_code=403, text="rate limit exceeded"))
        client = GitHubPRClient(http=http, cache_dir=tmp_path / "cache")
        with pytest.raises(PRMergeError, match="GitHub Token"):
            client.list_open_prs()

    def test_fetch_missing_patch_generates_unified_diff(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pr_merge, "get_github_api_auth_headers", lambda: {})
        monkeypatch.setattr(pr_merge, "get_update_download_requests_proxies", lambda: None)

        def fake_get(url, **kwargs):
            if "/pulls/99/files" in url:
                return _FakeResp(status_code=200, json_data=[{
                    "filename": "module/big.py",
                    "status": "modified",
                    "patch": None,
                    "sha": "headblob",
                }])
            if "headsha/module/big.py" in url:
                return _FakeResp(status_code=200, content=b"a = 1\nb = 20\n")
            if "basesha/module/big.py" in url:
                return _FakeResp(status_code=200, content=b"a = 1\nb = 2\n")
            return _FakeResp(status_code=404)

        client = GitHubPRClient(http=Mock(get=fake_get), cache_dir=tmp_path / "cache")
        pr = PRSummary(
            number=99, title="Big file", author="dev", state="open", draft=False,
            updated_at="", head_sha="headsha", base_ref="main",
            html_url="https://github.com/moesnow/March7thAssistant/pull/99", base_sha="basesha",
        )
        bundle = client.get_pr_bundle(pr)
        assert len(bundle.files) == 1
        assert bundle.files[0].patch is not None
        assert "-b = 2" in bundle.files[0].patch
        assert "+b = 20" in bundle.files[0].patch


class TestPRMergeManager:
    def test_workspace_apply_reselect_from_clean_base_and_rollback(self, tmp_path):
        install = tmp_path / "repo"
        patches = tmp_path / "patches"
        (install / "module").mkdir(parents=True)
        (install / "assets" / "config").mkdir(parents=True)
        (install / "assets" / "config" / "version.txt").write_text("v1.0.0", encoding="utf-8")
        target = install / "module" / "demo.py"
        target.write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n", encoding="utf-8")

        mgr = PRMergeManager(install_dir=install, patches_dir=patches, frozen=False, local_version="v1.0.0")

        pr1 = PRPatchBundle(
            number=1, title="PR1", head_sha="h1", base_ref="main",
            files=(
                PRFileChange(
                    filename="module/demo.py", status="modified",
                    patch="@@ -1,2 +1,2 @@\n-a = 1\n+a = 10\n b = 2\n",
                ),
                PRFileChange(
                    filename="module/extra.py", status="added",
                    patch="@@ -0,0 +1,1 @@\n+EXTRA = True\n",
                ),
            ),
        )
        pr2 = PRPatchBundle(
            number=2, title="PR2", head_sha="h2", base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py", status="modified",
                patch="@@ -4,2 +4,2 @@\n d = 4\n-e = 5\n+e = 50\n",
            ),),
        )

        # 先应用 PR1
        plan1 = mgr.preview_merge([pr1])
        assert plan1.ok
        state1 = mgr.apply_merge([pr1], plan1)
        assert state1.active and state1.pr_numbers == [1]
        assert "a = 10" in target.read_text(encoding="utf-8")
        assert (install / "module" / "extra.py").is_file()

        # 在已融合 PR1 的情况下重新选择 PR1 + PR2，必须基于干净的 v1.0.0 基准预演
        plan12 = mgr.preview_merge([pr1, pr2])
        assert plan12.ok, plan12.conflicts
        state12 = mgr.apply_merge([pr1, pr2], plan12)
        assert state12.pr_numbers == [1, 2]
        content = target.read_text(encoding="utf-8")
        assert "a = 10" in content and "e = 50" in content

        # 检测到本地手动修改时拒绝普通回滚，force=True 可还原
        target.write_text("# user edited\n", encoding="utf-8")
        with pytest.raises(PRRollbackModifiedError) as exc_info:
            mgr.rollback(force=False)
        assert "module/demo.py" in exc_info.value.modified_files

        result = mgr.rollback(force=True)
        assert result.restored_count == 1
        assert result.removed_count == 1
        assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n"
        assert not (install / "module" / "extra.py").exists()
        assert mgr.get_state() is None

    def test_transaction_failure_rolls_back_written_files(self, tmp_path, monkeypatch):
        install = tmp_path / "repo"
        patches = tmp_path / "patches"
        (install / "module").mkdir(parents=True)
        f1 = install / "module" / "f1.py"
        f2 = install / "module" / "f2.py"
        f1.write_text("x = 1\n", encoding="utf-8")
        f2.write_text("y = 2\n", encoding="utf-8")

        mgr = PRMergeManager(install_dir=install, patches_dir=patches, frozen=False, local_version="v1.0.0")
        pr = PRPatchBundle(
            number=10, title="Fail mid-write", head_sha="hh", base_ref="main",
            files=(
                PRFileChange(filename="module/f1.py", status="modified", patch="@@ -1,1 +1,1 @@\n-x = 1\n+x = 9\n"),
                PRFileChange(filename="module/f2.py", status="modified", patch="@@ -1,1 +1,1 @@\n-y = 2\n+y = 9\n"),
            ),
        )
        plan = mgr.preview_merge([pr])
        assert plan.ok

        orig_write = mgr._atomic_write_bytes
        count = {"n": 0}

        def flaky_write(dest, data):
            count["n"] += 1
            if count["n"] == 2:
                raise OSError("disk full")
            return orig_write(dest, data)

        monkeypatch.setattr(mgr, "_atomic_write_bytes", flaky_write)
        with pytest.raises(PRMergeError, match="已自动回滚"):
            mgr.apply_merge([pr], plan)

        assert f1.read_text(encoding="utf-8") == "x = 1\n"
        assert f2.read_text(encoding="utf-8") == "y = 2\n"
        assert mgr.get_state() is None


class TestPROverlay:
    def test_overlay_loads_modules_and_auto_disables_on_version_change(self, tmp_path):
        patches = tmp_path / "pr_patches"
        overlay = patches / "overlay" / "module" / "_pr_overlay_test_pkg"
        overlay.mkdir(parents=True)
        (overlay / "__init__.py").write_text("VALUE = 'from_overlay'\n", encoding="utf-8")
        (overlay / "sub.py").write_text("ANSWER = 42\n", encoding="utf-8")

        state_file = patches / "state.json"
        state_file.write_text(json.dumps({
            "active": True,
            "mode": "overlay",
            "base_version": "v1.0.0",
            "removed_modules": ["module._pr_overlay_removed_mod"],
        }), encoding="utf-8")

        try:
            installed = pr_overlay.install_pr_overlay(
                force=True, patches_dir=patches, local_version="v1.0.0",
            )
            assert installed is not None
            mod = importlib.import_module("module._pr_overlay_test_pkg.sub")
            assert mod.ANSWER == 42
            with pytest.raises(ModuleNotFoundError):
                importlib.import_module("module._pr_overlay_removed_mod")

            # 版本升级后自动停用熔断
            pr_overlay.uninstall_pr_overlay()
            res = pr_overlay.install_pr_overlay(
                force=True, patches_dir=patches, local_version="v1.1.0",
            )
            assert res is None
            updated_state = json.loads(state_file.read_text(encoding="utf-8"))
            assert updated_state["active"] is False
            assert updated_state["disabled_reason"] == "version_changed"
        finally:
            pr_overlay.uninstall_pr_overlay()
            for name in list(sys.modules):
                if name.startswith("module._pr_overlay_test_pkg"):
                    sys.modules.pop(name, None)

    def test_is_pr_merged_version_states(self, tmp_path):
        patches = tmp_path / "pr_patches"
        patches.mkdir(parents=True)
        assert not pr_overlay.is_pr_merged_version(patches_dir=patches, local_version="v1.0.0")

        state_file = patches / "state.json"
        state_file.write_text(json.dumps({
            "active": True,
            "mode": "overlay",
            "base_version": "v1.0.0",
            "prs": [{"number": 101}],
        }), encoding="utf-8")
        assert pr_overlay.is_pr_merged_version(patches_dir=patches, local_version="v1.0.0")
        assert not pr_overlay.is_pr_merged_version(patches_dir=patches, local_version="v1.1.0")


def test_fetch_pr_head_file_fork_and_blob_fallback(monkeypatch, tmp_path):
    import base64

    monkeypatch.setattr(pr_merge, "get_github_api_auth_headers", lambda: {})
    monkeypatch.setattr(pr_merge, "get_update_download_requests_proxies", lambda: None)

    def fake_get(url, **kwargs):
        if "blobsha123" in url:
            encoded = base64.b64encode(b"from_blob = True\n").decode("ascii")
            return _FakeResp(status_code=200, json_data={"encoding": "base64", "content": encoded})
        return _FakeResp(status_code=404)

    client = GitHubPRClient(http=Mock(get=fake_get), cache_dir=tmp_path / "cache")
    bundle = PRPatchBundle(
        number=77, title="Fork PR", head_sha="deadbeef", base_ref="main",
        head_repo="someone/March7thAssistant",
    )
    change = PRFileChange(
        filename="module/x.py", status="modified",
        raw_url="https://github.com/someone/March7thAssistant/raw/deadbeef/module/x.py",
        head_blob_sha="blobsha123",
    )
    assert client.fetch_pr_head_file(bundle, change) == b"from_blob = True\n"
