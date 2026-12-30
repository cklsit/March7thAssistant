"""PR 融合更新设置卡与工作台对话框 UI 测试。"""
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QWidget

from app.card.pr_merge_setting_card import PRMergeSettingCard
from app.pr_merge_dialog import PRMergeDialog
from module.update.pr_merge import PRMergeManager, PRMergeState, PRSummary
from module.update.pr_patcher import FileConflict, MergePlanResult


@pytest.fixture
def temp_manager(tmp_path):
    install = tmp_path / "repo"
    patches = tmp_path / "patches"
    (install / "assets" / "config").mkdir(parents=True)
    (install / "assets" / "config" / "version.txt").write_text("v1.0.0", encoding="utf-8")
    return PRMergeManager(install_dir=install, patches_dir=patches, frozen=False, local_version="v1.0.0")


def test_setting_card_reflects_idle_active_and_outdated_states(qtbot, temp_manager):
    card = PRMergeSettingCard(manager=temp_manager)
    qtbot.addWidget(card)
    assert card.openButton.text() == "选择 PR"
    assert not card.rollbackButton.isVisible()

    # Active state
    active_state = PRMergeState(
        active=True,
        mode="workspace",
        base_version="v1.0.0",
        applied_at="2026-12-30T10:00:00+00:00",
        prs=[{"number": 101}, {"number": 102}],
    )
    temp_manager._write_state(active_state)
    card.refresh_state()
    assert card.openButton.text() == "管理 PR"
    assert not card.rollbackButton.isHidden()
    assert "#101" in card.contentLabel.text() and "#102" in card.contentLabel.text()

    # Outdated version state
    outdated = PRMergeState(
        active=False,
        mode="overlay",
        base_version="v0.9.0",
        applied_at="2026-12-29T10:00:00+00:00",
        disabled_reason="version_changed",
    )
    temp_manager._write_state(outdated)
    card.refresh_state()
    assert "自动停用" in card.contentLabel.text()
    assert not card.rollbackButton.isHidden()


def test_dialog_loads_filters_selects_and_removes_conflicting_pr(qtbot, temp_manager):
    window = QWidget()
    window.resize(1280, 760)
    qtbot.addWidget(window)

    pr1 = PRSummary(
        number=101, title="Fix login timeout", author="alice", state="open", draft=False,
        updated_at="2026-12-30T09:00:00Z", head_sha="h1", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/101", body="Fixes login.",
    )
    pr2 = PRSummary(
        number=102, title="Optimize OCR speed", author="bob", state="open", draft=True,
        updated_at="2026-12-30T08:00:00Z", head_sha="h2", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/102", body="Speeds up OCR.",
    )
    client = Mock()
    dialog = PRMergeDialog(window, manager=temp_manager, client=client, auto_load=False)
    qtbot.addWidget(dialog)

    dialog._on_prs_loaded([pr1, pr2])
    assert len(dialog._rows) == 2

    # 搜索筛选
    dialog.searchBox.setText("ocr")
    dialog._render_pr_list()
    assert list(dialog._rows.keys()) == [102]

    # 清空搜索并勾选两个 PR
    dialog.searchBox.setText("")
    dialog._render_pr_list()
    dialog._on_pr_toggled(101, True)
    dialog._on_pr_toggled(102, True)
    assert dialog._selected_numbers == [101, 102]
    # 尚未预检时允许点击「融合并应用」，点击后会自动先执行预检
    assert dialog.applyButton.isEnabled()

    # 模拟冲突结果，确认应用按钮被禁用且可一键移除冲突 PR
    conflict_plan = MergePlanResult(
        ok=False,
        selected_prs=(101, 102),
        conflicts=[FileConflict(
            filename="module/demo.py",
            reason="PR #101 与 PR #102 冲突",
            kind="pr_conflict",
            pr_numbers=(101, 102),
        )],
    )
    dialog._on_preview_completed(conflict_plan, [], False)
    assert not dialog.applyButton.isEnabled()
    assert dialog._badge_for_pr(101) == "冲突"
    assert dialog._badge_for_pr(102) == "冲突"

    dialog._remove_selected_pr(102)
    assert dialog._selected_numbers == [101]
    assert dialog.applyButton.isEnabled()


def test_dialog_blocks_apply_when_task_running(qtbot, temp_manager, monkeypatch):
    window = QWidget()
    window.resize(1280, 760)
    window.runController = Mock(isTaskRunning=Mock(return_value=True))
    qtbot.addWidget(window)

    monkeypatch.setattr("app.card.pr_merge_setting_card.read_active_run", lambda: None)

    pr1 = PRSummary(
        number=101, title="Test PR", author="alice", state="open", draft=False,
        updated_at="", head_sha="h1", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/101",
    )
    dialog = PRMergeDialog(window, manager=temp_manager, client=Mock(), auto_load=False)
    qtbot.addWidget(dialog)
    dialog._on_prs_loaded([pr1])
    dialog._on_pr_toggled(101, True)
    dialog._on_apply_clicked()
    assert "停止正在运行的任务" in dialog.statusStrip.textLabel.text()
