"""PR 融合更新设置卡、虚拟化工作台对话框与更新禁用逻辑 UI 测试。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QWidget

from app.card.pr_merge_setting_card import PRMergeSettingCard
from app.pr_merge_dialog import PRMergeDialog
from app.tools import check_update
from module.update import pr_overlay
from module.update.pr_merge import PRMergeManager, PRMergeState, PRSummary
from module.update.pr_patcher import MergePlanResult, MergeRiskNotice, MergedFileAction
from tasks import version as version_task
from tasks.version import app_update as app_update_task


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


def test_dialog_virtual_list_filters_and_risk_notice(qtbot, temp_manager):
    window = QWidget()
    window.resize(1280, 760)
    qtbot.addWidget(window)

    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    old_iso = (now - timedelta(days=15)).isoformat().replace("+00:00", "Z")

    pr1 = PRSummary(
        number=101, title="Fix login timeout", author="alice", state="open", draft=False,
        updated_at=recent_iso, head_sha="h1", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/101", body="Fixes login.",
    )
    pr2 = PRSummary(
        number=102, title="Optimize OCR speed", author="bob", state="open", draft=True,
        updated_at=old_iso, head_sha="h2", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/102", body="Speeds up OCR.",
    )
    pr3 = PRSummary(
        number=103, title="Add author filter", author="alice", state="open", draft=False,
        updated_at=recent_iso, head_sha="h3", base_ref="main",
        html_url="https://github.com/moesnow/March7thAssistant/pull/103", body="Adds filter.",
    )

    dialog = PRMergeDialog(window, manager=temp_manager, client=Mock(), auto_load=False)
    qtbot.addWidget(dialog)
    assert not hasattr(dialog, "checkButton")

    dialog._on_prs_loaded([pr1, pr2, pr3])
    assert dialog.prModel.rowCount() == 3

    # 作者筛选
    alice_idx = dialog.authorCombo.findData("alice")
    assert alice_idx >= 0
    dialog.authorCombo.setCurrentIndex(alice_idx)
    assert dialog.prModel.rowCount() == 2

    # 标题搜索叠加
    dialog.searchBox.setText("timeout")
    assert dialog.prModel.rowCount() == 1
    assert dialog.prModel.pr_at(0).number == 101

    # 重置筛选
    dialog._reset_filters()
    assert dialog.prModel.rowCount() == 3

    # 日期筛选（24 小时内）
    day_idx = dialog.dateCombo.findData(1)
    dialog.dateCombo.setCurrentIndex(day_idx)
    assert dialog.prModel.rowCount() == 2
    dialog._reset_filters()

    # 多选与风险提示确认文案
    dialog._on_pr_toggled(101, True)
    dialog._on_pr_toggled(102, True)
    assert dialog._selected_numbers == [101, 102]
    assert "2" in dialog.applyButton.text()

    risk_plan = MergePlanResult(
        ok=True,
        selected_prs=(101, 102),
        actions=[MergedFileAction("module/demo.py", "modify", b"x = 2\n", target_layer="workspace")],
        risks=[MergeRiskNotice(
            filename="module/demo.py",
            kind="override_pr",
            pr_numbers=(101, 102),
            reason="已以 PR #102 为准覆盖",
        )],
    )
    title, msg, yes_text = dialog._build_confirm_message(risk_plan)
    assert "风险" in title
    assert "module/demo.py" in msg
    assert "禁用官方更新" in msg
    assert "继续融合" in yes_text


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


def test_update_checks_disabled_on_pr_merged_version(qtbot, monkeypatch):
    state = {"active": True, "mode": "overlay", "base_version": "v1.0.0", "prs": [{"number": 1766}]}
    monkeypatch.setattr(pr_overlay, "get_active_pr_merge_state", lambda **kw: state)
    monkeypatch.setattr(pr_overlay, "is_pr_merged_version", lambda **kw: True)

    # GUI 启动检查静默跳过，不启动 UpdateThread
    win = QWidget()
    win.setDetectedUpdateVersion = Mock()
    qtbot.addWidget(win)
    notice_mock = Mock()
    monkeypatch.setattr(check_update, "show_update_notice", notice_mock)
    check_update.checkUpdate(win, flag=True)
    assert not notice_mock.called
    assert not hasattr(win, "update_thread")
    win.setDetectedUpdateVersion.assert_called_with(None)

    # GUI 手动点击检查更新提示已禁用
    check_update.checkUpdate(win, flag=False, silent=False)
    assert notice_mock.called
    assert "禁用" in notice_mock.call_args.kwargs.get("title", "")

    # 主循环 version.start() 与 CLI app_update.start() 均不发起检测
    check_fn = Mock()
    monkeypatch.setattr(version_task, "check_for_update", check_fn)
    monkeypatch.setattr(app_update_task, "check_for_update", check_fn)
    version_task.start()
    app_update_task.start()
    assert not check_fn.called
