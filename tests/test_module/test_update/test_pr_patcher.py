"""PR 补丁解析、冲突预检与安全校验测试。"""
import pytest

from module.update.pr_patcher import (
    HunkApplyError,
    PRFileChange,
    PRPatchBundle,
    apply_hunks_to_text,
    classify_file_for_mode,
    compute_git_blob_sha1,
    parse_unified_patch,
    plan_pr_merge,
    validate_repo_relative_path,
)


def _mem_reader(mapping: dict[str, bytes]):
    return lambda path: mapping.get(path)


class TestPathAndModeClassification:
    @pytest.mark.parametrize("bad_path", [
        "",
        "/etc/passwd",
        "../secret.py",
        "app/../../evil.py",
        "C:/Windows/System32/a.py",
        "app\\main.py",
        "app/a\x00.py",
        ".git/config",
        "userdata/config.yaml",
        "logs/app.log",
        "3rdparty/WebBrowser/UserProfile/Default/Cookies",
        "tools/run.exe",
        "module/hack.dll",
        "module/mod.pyd",
        "scripts/install.ps1",
        "scripts/run.bat",
    ])
    def test_rejects_unsafe_paths(self, bad_path):
        ok, reason, _ = validate_repo_relative_path(bad_path)
        assert not ok, f"应当拒绝路径: {bad_path}"
        assert reason

    def test_frozen_classification_rules(self):
        assert classify_file_for_mode("module/foo/bar.py", frozen=True)[0] == "overlay"
        assert classify_file_for_mode("app/pages/demo.py", frozen=True)[0] == "overlay"
        assert classify_file_for_mode("assets/config/data.json", frozen=True)[0] == "asset"
        assert classify_file_for_mode("assets/config/data.json", frozen=True, macos_bundle=True)[0] == "unsupported"
        assert classify_file_for_mode("assets/config/version.txt", frozen=True)[0] == "unsupported"
        assert classify_file_for_mode("assets/binary/7za.exe", frozen=True)[0] == "unsupported"
        assert classify_file_for_mode("app.py", frozen=True)[0] == "unsupported"
        assert classify_file_for_mode("main.py", frozen=True)[0] == "unsupported"
        assert classify_file_for_mode("March7th Launcher.spec", frozen=True)[0] == "unsupported"
        assert classify_file_for_mode("tests/test_demo.py", frozen=True)[0] == "skip"
        assert classify_file_for_mode("docs/guide.md", frozen=True)[0] == "skip"
        assert classify_file_for_mode("README_EN.md", frozen=True)[0] == "skip"
        assert classify_file_for_mode(".github/workflows/ci.yml", frozen=True)[0] == "skip"
        assert classify_file_for_mode("module/foo.py", frozen=False)[0] == "workspace"


class TestUnifiedPatchAndEOL:
    def test_preserves_crlf_and_no_trailing_newline(self):
        base = "line1\r\nline2\r\nline3\r\n"
        patch = "@@ -1,3 +1,3 @@\n line1\n-line2\n+LINE2\n line3\n"
        hunks = parse_unified_patch(patch)
        merged, ranges = apply_hunks_to_text(base, hunks)
        assert merged == "line1\r\nLINE2\r\nline3\r\n"
        assert ranges == [(0, 3)]

        base_no_nl = "alpha\nbeta"
        patch_no_nl = "@@ -1,2 +1,2 @@\n alpha\n-beta\n\\ No newline at end of file\n+BETA\n\\ No newline at end of file\n"
        merged_no_nl, _ = apply_hunks_to_text(base_no_nl, parse_unified_patch(patch_no_nl))
        assert merged_no_nl == "alpha\nBETA"

    def test_context_mismatch_raises(self):
        base = "a = 1\nb = 2\nc = 3\n"
        patch = "@@ -1,3 +1,3 @@\n a = 1\n-b = 999\n+b = 20\n c = 3\n"
        with pytest.raises(HunkApplyError):
            apply_hunks_to_text(base, parse_unified_patch(patch))


class TestPlanPRMerge:
    def test_single_and_multi_non_overlapping_prs_same_file(self):
        base_code = (
            "def alpha():\n"
            "    return 1\n"
            "\n"
            "def middle_a():\n"
            "    return 'a'\n"
            "\n"
            "def middle_b():\n"
            "    return 'b'\n"
            "\n"
            "def beta():\n"
            "    return 2\n"
        )
        base = {"module/demo.py": base_code.encode("utf-8")}
        pr1 = PRPatchBundle(
            number=101,
            title="Update alpha",
            head_sha="aaa",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="modified",
                patch="@@ -1,3 +1,4 @@\n def alpha():\n-    return 1\n+    # added\n+    return 10\n \n",
            ),),
        )
        pr2 = PRPatchBundle(
            number=102,
            title="Update beta",
            head_sha="bbb",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="modified",
                patch="@@ -9,3 +9,3 @@\n \n def beta():\n-    return 2\n+    return 20\n",
            ),),
        )
        plan = plan_pr_merge([pr1, pr2], _mem_reader(base), frozen=False)
        assert plan.ok, plan.conflicts
        assert plan.selected_prs == (101, 102)
        assert len(plan.actions) == 1
        merged_text = plan.actions[0].content.decode("utf-8")
        assert "return 10" in merged_text
        assert "return 20" in merged_text
        assert "# added" in merged_text

    def test_detects_conflict_between_two_prs_on_same_lines(self):
        base = {"module/demo.py": b"x = 1\ny = 2\nz = 3\n"}
        pr1 = PRPatchBundle(
            number=201,
            title="Change y to 10",
            head_sha="111",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="modified",
                patch="@@ -1,3 +1,3 @@\n x = 1\n-y = 2\n+y = 10\n z = 3\n",
            ),),
        )
        pr2 = PRPatchBundle(
            number=202,
            title="Change y to 20",
            head_sha="222",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="modified",
                patch="@@ -1,3 +1,3 @@\n x = 1\n-y = 2\n+y = 20\n z = 3\n",
            ),),
        )
        # strict 模式阻断
        strict_plan = plan_pr_merge([pr1, pr2], _mem_reader(base), frozen=False, conflict_policy="strict")
        assert not strict_plan.ok
        assert any(c.kind == "pr_conflict" and set(c.pr_numbers) == {201, 202} for c in strict_plan.conflicts)

        # 默认 prefer_pr 模式：以编号较大的 PR 为准覆盖并标注风险
        pr_plan = plan_pr_merge(
            [pr1, pr2],
            _mem_reader(base),
            frozen=False,
            head_reader=lambda b, ch: b"x = 1\ny = 20\nz = 3\n" if b.number == 202 else b"x = 1\ny = 10\nz = 3\n",
        )
        assert pr_plan.ok, pr_plan.conflicts
        assert pr_plan.actions[0].content == b"x = 1\ny = 20\nz = 3\n"
        assert any(r.kind == "override_pr" and r.pr_numbers == (201, 202) for r in pr_plan.risks)

    def test_detects_conflict_with_base_version(self):
        base = {"module/demo.py": b"val = 'local_changed'\n"}
        pr = PRPatchBundle(
            number=301,
            title="Modify val",
            head_sha="333",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="modified",
                patch="@@ -1,1 +1,1 @@\n-val = 'original'\n+val = 'pr'\n",
            ),),
        )
        strict_plan = plan_pr_merge([pr], _mem_reader(base), frozen=False, conflict_policy="strict")
        assert not strict_plan.ok
        assert any(c.kind == "base_conflict" and c.pr_numbers == (301,) for c in strict_plan.conflicts)

        # 默认 prefer_pr 模式：拉取 PR 完整文件覆盖并标注 override_base 风险
        prefer_plan = plan_pr_merge(
            [pr],
            _mem_reader(base),
            frozen=False,
            head_reader=lambda _b, _ch: b"val = 'pr'\n",
        )
        assert prefer_plan.ok, prefer_plan.conflicts
        assert prefer_plan.actions[0].content == b"val = 'pr'\n"
        assert any(r.kind == "override_base" and r.pr_numbers == (301,) for r in prefer_plan.risks)

        # 删除冲突也以 PR 为准并标注 delete_override
        pr_del = PRPatchBundle(
            number=302,
            title="Delete file",
            head_sha="334",
            base_ref="main",
            files=(PRFileChange(
                filename="module/demo.py",
                status="removed",
                patch="@@ -1,1 +0,0 @@\n-val = 'original'\n",
            ),),
        )
        del_plan = plan_pr_merge([pr_del], _mem_reader(base), frozen=False)
        assert del_plan.ok, del_plan.conflicts
        assert del_plan.actions[0].action == "remove"
        assert any(r.kind == "delete_override" and r.pr_numbers == (302,) for r in del_plan.risks)

    def test_binary_three_way_check_and_pair_conflict(self):
        orig = b"\x89PNG\r\n\x1a\nold"
        new1 = b"\x89PNG\r\n\x1a\nnew1"
        new2 = b"\x89PNG\r\n\x1a\nnew2"
        orig_sha = compute_git_blob_sha1(orig)

        pr_ok = PRPatchBundle(
            number=401,
            title="Replace icon 1",
            head_sha="444",
            base_ref="main",
            files=(PRFileChange(
                filename="assets/icon.png",
                status="modified",
                is_binary=True,
                base_blob_sha=orig_sha,
                head_blob_sha=compute_git_blob_sha1(new1),
                head_bytes=new1,
            ),),
        )
        pr_other = PRPatchBundle(
            number=402,
            title="Replace icon 2",
            head_sha="445",
            base_ref="main",
            files=(PRFileChange(
                filename="assets/icon.png",
                status="modified",
                is_binary=True,
                base_blob_sha=orig_sha,
                head_blob_sha=compute_git_blob_sha1(new2),
                head_bytes=new2,
            ),),
        )

        # strict 模式下：与本地基准不同 -> base_conflict
        plan_mismatch = plan_pr_merge([pr_ok], _mem_reader({"assets/icon.png": b"drifted"}), frozen=True, conflict_policy="strict")
        assert not plan_mismatch.ok
        assert plan_mismatch.conflicts[0].kind == "base_conflict"

        # strict 模式下：两个 PR 修改同一二进制文件且内容不同 -> pr_conflict
        plan_pair = plan_pr_merge([pr_ok, pr_other], _mem_reader({"assets/icon.png": orig}), frozen=True, conflict_policy="strict")
        assert not plan_pair.ok
        assert any(c.kind == "pr_conflict" for c in plan_pair.conflicts)

        # 默认 prefer_pr 模式下：以 PR 为准覆盖并产生风险提示
        plan_prefer_pair = plan_pr_merge([pr_ok, pr_other], _mem_reader({"assets/icon.png": b"drifted"}), frozen=True)
        assert plan_prefer_pair.ok
        assert plan_prefer_pair.actions[0].content == new2
        assert len(plan_prefer_pair.risks) == 2

        # 单个 PR 与基准一致 -> 通过且无风险
        plan_single = plan_pr_merge([pr_ok], _mem_reader({"assets/icon.png": orig}), frozen=True)
        assert plan_single.ok and not plan_single.risks

    def test_validates_merged_python_json_yaml_syntax(self):
        base = {
            "module/bad.py": b"def ok():\n    return 1\n",
            "assets/data.json": b'{"a": 1}\n',
        }
        pr = PRPatchBundle(
            number=501,
            title="Break syntax",
            head_sha="555",
            base_ref="main",
            files=(
                PRFileChange(
                    filename="module/bad.py",
                    status="modified",
                    patch="@@ -1,2 +1,2 @@\n def ok():\n-    return 1\n+    return (1 +\n",
                ),
                PRFileChange(
                    filename="assets/data.json",
                    status="modified",
                    patch='@@ -1,1 +1,1 @@\n-{"a": 1}\n+{"a": }\n',
                ),
            ),
        )
        plan = plan_pr_merge([pr], _mem_reader(base), frozen=False)
        assert not plan.ok
        assert all(c.kind == "syntax_error" for c in plan.conflicts)
        assert len(plan.conflicts) == 2

    def test_frozen_skips_tests_and_docs_and_warns_deps_in_workspace(self):
        base = {
            "module/feat.py": b"VAL = 1\n",
            "pyproject.toml": b"[project]\nname = 'x'\n",
        }
        pr = PRPatchBundle(
            number=601,
            title="Feat with tests and docs",
            head_sha="666",
            base_ref="main",
            files=(
                PRFileChange(
                    filename="module/feat.py",
                    status="modified",
                    patch="@@ -1,1 +1,1 @@\n-VAL = 1\n+VAL = 2\n",
                ),
                PRFileChange(
                    filename="tests/test_feat.py",
                    status="added",
                    patch="@@ -0,0 +1,1 @@\n+assert True\n",
                ),
                PRFileChange(
                    filename="docs/feat.md",
                    status="added",
                    patch="@@ -0,0 +1,1 @@\n+# Doc\n",
                ),
            ),
        )
        frozen_plan = plan_pr_merge([pr], _mem_reader(base), frozen=True)
        assert frozen_plan.ok
        assert [a.filename for a in frozen_plan.actions] == ["module/feat.py"]
        assert frozen_plan.actions[0].target_layer == "overlay"
        assert set(frozen_plan.skipped_files) == {"tests/test_feat.py", "docs/feat.md"}

        pr_dep = PRPatchBundle(
            number=602,
            title="Bump dep",
            head_sha="667",
            base_ref="main",
            files=(PRFileChange(
                filename="pyproject.toml",
                status="modified",
                patch="@@ -1,2 +1,2 @@\n [project]\n-name = 'x'\n+name = 'y'\n",
            ),),
        )
        ws_plan = plan_pr_merge([pr_dep], _mem_reader(base), frozen=False)
        assert ws_plan.ok
        assert ws_plan.warnings
