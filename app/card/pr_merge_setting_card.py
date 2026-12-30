"""设置页「PR 融合更新」精简入口卡片。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QPushButton
from qfluentwidgets import MessageBox, SettingCard

from app.common.icon import UiIcon
from app.common.mascot import Mascot
from app.common.notice import NoticeEvent
from app.components.mascot_dialog import add_mascot
from app.components.pill_label import PillLabel
from app.components.update_notice import show_update_notice
from module.localization import tr
from module.update.pr_merge import PRMergeManager, PRRollbackModifiedError
from utils.desktop_twin import in_desktop_twin
from utils.runs import read_active_run


def is_merge_blocked_by_runtime(window) -> str | None:
    """检查当前是否有运行中的任务或桌面分身，有则返回阻塞原因。"""
    if in_desktop_twin():
        return tr("请在主桌面执行 PR 融合更新或还原操作。")
    twin_active = getattr(getattr(window, "toolsInterface", None), "desktopTwinActive", None)
    if callable(twin_active) and twin_active():
        return tr("请先关闭桌面分身后再执行 PR 融合更新或还原操作。")
    running = getattr(window, "runController", None)
    if running is not None and callable(getattr(running, "isTaskRunning", None)) and running.isTaskRunning():
        return tr("请先停止正在运行的任务后再执行 PR 融合更新或还原操作。")
    if read_active_run() is not None:
        return tr("检测到后台仍有任务正在运行，请等待其结束后再试。")
    return None


def prompt_restart_after_pr_change(window, title: str, message: str) -> None:
    """提示用户重启小助手使 PR 融合/还原生效，避免并发实例锁冲突。"""
    dialog = MessageBox(title, message, window)
    dialog.yesButton.setText(tr("关闭小助手"))
    dialog.cancelButton.setText(tr("稍后手动重启"))
    add_mascot(dialog, Mascot.STAMP, level=NoticeEvent.COMPLETED.level)
    if dialog.exec() and window is not None and hasattr(window, "quitApp"):
        window.quitApp()


class PRMergeSettingCard(SettingCard):
    """设置 → 更新 页里的 PR 融合更新入口卡片（单行摘要 + 实验性标签 + 精简操作按钮）。"""

    stateChanged = Signal()

    def __init__(self, parent=None, *, manager: PRMergeManager | None = None):
        self.manager = manager if manager is not None else PRMergeManager()
        super().__init__(
            UiIcon.MERGE,
            tr("PR 融合更新"),
            tr("从 GitHub Open PR 拉取并融合更新，支持多 PR 冲突检测与批量合并"),
            parent,
        )

        # 在标题后放置「实验性」胶囊标签
        self.betaPill = PillLabel(tr("实验性"), self)
        self.vBoxLayout.removeWidget(self.titleLabel)
        from PySide6.QtWidgets import QHBoxLayout
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        title_row.addWidget(self.titleLabel)
        title_row.addWidget(self.betaPill)
        title_row.addStretch(1)
        self.vBoxLayout.insertLayout(0, title_row)

        self.rollbackButton = QPushButton(tr("还原原版"), self)
        self.openButton = QPushButton(tr("选择 PR"), self)
        self.hBoxLayout.addWidget(self.rollbackButton, 0, Qt.AlignmentFlag.AlignRight)
        self.hBoxLayout.addSpacing(8)
        self.hBoxLayout.addWidget(self.openButton, 0, Qt.AlignmentFlag.AlignRight)
        self.hBoxLayout.addSpacing(16)

        self.rollbackButton.clicked.connect(self._on_rollback_clicked)
        self.openButton.clicked.connect(self._on_open_clicked)

        self.refresh_state()

    def refresh_state(self) -> None:
        state = self.manager.get_state()
        current_version = self.manager.local_version() or tr("未知版本")

        if state is None or (not state.active and not state.disabled_reason and not state.files):
            text = tr("从 GitHub Open PR 拉取并融合更新，支持多 PR 冲突检测与批量合并")
            self.contentLabel.setText(text)
            self.contentLabel.setToolTip(text)
            self.rollbackButton.setVisible(False)
            self.openButton.setText(tr("选择 PR"))
            return

        if state.disabled_reason == "version_changed" or state.is_version_outdated(current_version):
            base_ver = state.base_version or tr("旧版本")
            text = tr("软件已更新至 {current}，原基于 {base} 的 PR 融合已自动停用").format(
                current=current_version,
                base=base_ver,
            )
            self.contentLabel.setText(text)
            self.contentLabel.setToolTip(text)
            self.rollbackButton.setVisible(True)
            self.openButton.setText(tr("管理 PR"))
            return

        if state.active:
            pr_nums = state.pr_numbers
            preview = "、".join(f"#{n}" for n in pr_nums[:4])
            if len(pr_nums) > 4:
                preview += tr(" 等")
            text = tr("已基于 {version} 融合 {count} 个 PR：{prs}").format(
                version=state.base_version or current_version,
                count=len(pr_nums),
                prs=preview,
            )
            self.contentLabel.setText(text)
            self.contentLabel.setToolTip(text)
            self.rollbackButton.setVisible(True)
            self.openButton.setText(tr("管理 PR"))
            return

        text = tr("从 GitHub Open PR 拉取并融合更新，支持多 PR 冲突检测与批量合并")
        self.contentLabel.setText(text)
        self.contentLabel.setToolTip(text)
        self.rollbackButton.setVisible(False)
        self.openButton.setText(tr("选择 PR"))

    def _on_open_clicked(self) -> None:
        from app.pr_merge_dialog import PRMergeDialog

        window = self.window()
        dialog = PRMergeDialog(window, manager=self.manager)
        dialog.stateChanged.connect(self.refresh_state)
        dialog.stateChanged.connect(self.stateChanged.emit)
        dialog.exec()
        self.refresh_state()

    def _on_rollback_clicked(self) -> None:
        window = self.window()
        blocked = is_merge_blocked_by_runtime(window)
        if blocked:
            show_update_notice(NoticeEvent.UNSAFE_TO_CONTINUE.level, blocked, title=tr("暂时无法还原"), parent=window)
            return

        confirm = MessageBox(
            tr("确认还原为原版"),
            tr("将移除当前已融合的 PR 补丁并恢复修改前的文件。还原完成后需要重新启动小助手才能生效。"),
            window,
        )
        confirm.yesButton.setText(tr("确认还原"))
        confirm.cancelButton.setText(tr("取消"))
        if not confirm.exec():
            return

        try:
            self.manager.rollback(force=False)
        except PRRollbackModifiedError as exc:
            force_confirm = MessageBox(
                tr("检测到本地文件已修改"),
                f"{exc}\n\n" + tr("是否仍要强制还原？"),
                window,
            )
            force_confirm.yesButton.setText(tr("强制还原"))
            force_confirm.cancelButton.setText(tr("取消"))
            if not force_confirm.exec():
                return
            try:
                self.manager.rollback(force=True)
            except Exception as force_exc:
                show_update_notice(
                    NoticeEvent.FAILED.level,
                    str(force_exc),
                    title=tr("还原失败"),
                    duration=-1,
                    parent=window,
                )
                return
        except Exception as exc:
            show_update_notice(
                NoticeEvent.FAILED.level,
                str(exc),
                title=tr("还原失败"),
                duration=-1,
                parent=window,
            )
            return

        self.refresh_state()
        self.stateChanged.emit()
        prompt_restart_after_pr_change(
            window,
            tr("已还原为原版"),
            tr("所有已融合的 PR 变更已撤销。请重新启动小助手以使还原完全生效。"),
        )
