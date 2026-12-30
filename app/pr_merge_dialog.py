"""PR 融合更新工作台对话框。

提供干净的双栏界面：
- 左栏：Open PR 列表（支持搜索筛选、勾选批量合并、高亮查看详情）；
- 右栏：已选 PR 清单与冲突预检结果 / 变更文件清单；
- 所有网络请求、冲突预检、应用与回滚均在后台 QThread 执行，不阻塞主界面。
"""
from __future__ import annotations

from datetime import datetime, timezone

from PySide6.QtCore import QThread, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    IndeterminateProgressBar,
    MessageBox,
    MessageBoxBase,
    PrimaryPushButton,
    PushButton,
    SearchLineEdit,
    StrongBodyLabel,
    SubtitleLabel,
    ToolButton,
)

from app.card.pr_merge_setting_card import is_merge_blocked_by_runtime, prompt_restart_after_pr_change
from app.common.icon import UiIcon
from app.common.notice import NoticeEvent
from app.common.scroll_dialog import SplitFadeDialogMixin, available_host_size
from app.components.pill_label import PillLabel
from app.overview.widgets import ElidedLabel, LinkButton
from app.pages.common import Divider, NoticeStrip, border_color, secondary, style_primary
from module.localization import tr
from module.update.pr_merge import (
    GitHubPRClient,
    PRMergeCancelledError,
    PRMergeManager,
    PRMergeState,
    PRRollbackModifiedError,
    PRSummary,
    parse_pr_reference,
)
from module.update.pr_patcher import MergePlanResult, PRPatchBundle

_ACTION_LABELS = {
    "add": "新增",
    "modify": "修改",
    "remove": "删除",
    "rename": "重命名",
}


def _format_relative_time(iso_text: str) -> str:
    if not iso_text:
        return ""
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        delta = max(0, int((now - dt).total_seconds()))
        if delta < 3600:
            return tr("{count} 分钟前").format(count=max(1, delta // 60))
        if delta < 86400:
            return tr("{count} 小时前").format(count=delta // 3600)
        return tr("{count} 天前").format(count=delta // 86400)
    except ValueError:
        return ""


class _PRListWorker(QThread):
    loaded = Signal(list)
    failed = Signal(str)

    def __init__(self, client: GitHubPRClient, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        try:
            prs = self.client.list_open_prs(page=1, per_page=50)
            if not self.isInterruptionRequested():
                self.loaded.emit(prs)
        except PRMergeCancelledError:
            pass
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class _PRFetchOneWorker(QThread):
    loaded = Signal(object)
    failed = Signal(str)

    def __init__(self, client: GitHubPRClient, pr_number: int, parent=None):
        super().__init__(parent)
        self.client = client
        self.pr_number = pr_number

    def run(self):
        try:
            pr = self.client.get_pr(self.pr_number)
            if not self.isInterruptionRequested():
                self.loaded.emit(pr)
        except PRMergeCancelledError:
            pass
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class _PRPreviewWorker(QThread):
    completed = Signal(object, list, bool)  # (MergePlanResult, list[PRPatchBundle], auto_apply)
    failed = Signal(str)

    def __init__(
        self,
        client: GitHubPRClient,
        manager: PRMergeManager,
        selected_prs: list[PRSummary],
        *,
        auto_apply: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.client = client
        self.manager = manager
        self.selected_prs = list(selected_prs)
        self.auto_apply = auto_apply

    def run(self):
        try:
            bundles: list[PRPatchBundle] = []
            for pr in self.selected_prs:
                if self.isInterruptionRequested():
                    return
                bundles.append(self.client.get_pr_bundle(pr))
            if self.isInterruptionRequested():
                return
            plan = self.manager.preview_merge(bundles, client=self.client)
            if not self.isInterruptionRequested():
                self.completed.emit(plan, bundles, self.auto_apply)
        except PRMergeCancelledError:
            pass
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class _PRApplyWorker(QThread):
    applied = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        client: GitHubPRClient,
        manager: PRMergeManager,
        bundles: list[PRPatchBundle],
        plan: MergePlanResult,
        *,
        force_replace: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.client = client
        self.manager = manager
        self.bundles = list(bundles)
        self.plan = plan
        self.force_replace = force_replace

    def run(self):
        try:
            state = self.manager.apply_merge(
                self.bundles,
                self.plan,
                client=self.client,
                force_replace_existing=self.force_replace,
            )
            if not self.isInterruptionRequested():
                self.applied.emit(state)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class PRListRow(CardWidget):
    """左侧 Open PR 列表中的单行紧凑卡片。"""

    toggled = Signal(int, bool)
    inspected = Signal(int)

    def __init__(self, pr: PRSummary, *, checked: bool = False, badge_text: str = "", parent=None):
        super().__init__(parent)
        self.pr = pr
        self.setBorderRadius(8)
        self.setFixedHeight(62)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)

        self.checkbox = CheckBox("", self)
        self.checkbox.setChecked(checked)
        self.checkbox.stateChanged.connect(lambda _s: self.toggled.emit(self.pr.number, self.checkbox.isChecked()))
        layout.addWidget(self.checkbox, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        num_label = CaptionLabel(f"#{pr.number}", self)
        secondary(num_label)
        top_row.addWidget(num_label)

        self.titleLabel = ElidedLabel(self, size=13)
        self.titleLabel.setFullText(pr.title or f"PR #{pr.number}")
        self.titleLabel.setToolTip(pr.title or f"PR #{pr.number}")
        top_row.addWidget(self.titleLabel, 1)

        if badge_text:
            self.badge = PillLabel(badge_text, self)
            top_row.addWidget(self.badge)
        elif pr.draft:
            self.badge = PillLabel(tr("草稿"), self)
            top_row.addWidget(self.badge)
        else:
            self.badge = None

        text_col.addLayout(top_row)

        rel_time = _format_relative_time(pr.updated_at)
        meta = f"@{pr.author}" + (f" · {rel_time}" if rel_time else "")
        self.metaLabel = secondary(CaptionLabel(meta, self))
        text_col.addWidget(self.metaLabel)

        layout.addLayout(text_col, 1)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.inspected.emit(self.pr.number)
        super().mouseReleaseEvent(event)

    def setCheckedSilently(self, checked: bool) -> None:
        self.checkbox.blockSignals(True)
        self.checkbox.setChecked(checked)
        self.checkbox.blockSignals(False)


def _make_clean_scroll(parent=None) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
    scroll = QScrollArea(parent)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setStyleSheet("QScrollArea{background: transparent; border: none;}")
    scroll.viewport().setObjectName("prScrollViewport")
    scroll.viewport().setStyleSheet("#prScrollViewport { background: transparent; }")

    container = QWidget(scroll)
    container.setAutoFillBackground(False)
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 4, 0)
    layout.setSpacing(6)
    layout.addStretch(1)
    scroll.setWidget(container)
    return scroll, container, layout


class PRMergeDialog(SplitFadeDialogMixin, MessageBoxBase):
    """PR 融合更新工作台对话框。"""

    stateChanged = Signal()

    def __init__(
        self,
        parent=None,
        *,
        manager: PRMergeManager | None = None,
        client: GitHubPRClient | None = None,
        auto_load: bool = True,
    ):
        super().__init__(parent=parent)
        self.manager = manager if manager is not None else PRMergeManager()
        self._active_workers: list[QThread] = []
        self._is_cancelled = False
        self.client = client if client is not None else GitHubPRClient(
            cancel_check=lambda: self._is_cancelled,
        )

        self._all_prs: dict[int, PRSummary] = {}
        self._ordered_pr_numbers: list[int] = []
        self._selected_numbers: list[int] = []
        self._inspected_number: int | None = None
        self._last_plan: MergePlanResult | None = None
        self._last_bundles: list[PRPatchBundle] = []
        self._last_plan_key: tuple[int, ...] = ()
        self._rows: dict[int, PRListRow] = {}
        self._busy = False

        # Pre-check existing state so already-merged PRs are marked cleanly
        existing_state = self.manager.get_state()
        self._active_pr_numbers: set[int] = set()
        if existing_state and existing_state.active and not existing_state.is_version_outdated(self.manager.local_version()):
            self._active_pr_numbers = set(existing_state.pr_numbers)

        self._build_ui(parent)
        self._update_selected_panel()
        self._update_buttons()

        if auto_load:
            self.load_open_prs()

    def _fade_targets(self):
        targets = [self.windowMask, self.widget]
        for scroll in (getattr(self, "leftScroll", None), getattr(self, "rightScroll", None)):
            if scroll is not None and scroll.widget() is not None:
                targets.append(scroll.widget())
        return targets

    def _build_ui(self, parent) -> None:
        host_w, host_h = available_host_size(parent)
        width = max(720, min(920, host_w - 80))
        height = max(480, min(650, host_h - 60))
        self.widget.setFixedSize(width, height)
        self.buttonGroup.hide()

        self.viewLayout.setContentsMargins(22, 20, 22, 18)
        self.viewLayout.setSpacing(12)

        # ── 顶部标题栏 ──
        header = QHBoxLayout()
        header.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.titleLabel = SubtitleLabel(tr("PR 融合更新"), self.widget)
        mode_note = (
            tr("当前为打包发行版：支持热融合 Python 模块与资源文件，自动跳过测试与文档。")
            if self.manager.frozen
            else tr("当前为源码运行模式：支持融合所有互不冲突的 PR 变更。")
        )
        self.subtitleLabel = secondary(CaptionLabel(mode_note, self.widget))
        self.subtitleLabel.setWordWrap(True)
        title_col.addWidget(self.titleLabel)
        title_col.addWidget(self.subtitleLabel)
        header.addLayout(title_col, 1)

        version_text = self.manager.local_version() or tr("未知版本")
        self.versionPill = PillLabel(tr("基准 {version}").format(version=version_text), self.widget)
        header.addWidget(self.versionPill, 0, Qt.AlignmentFlag.AlignTop)
        self.viewLayout.addLayout(header)

        # ── 搜索与工具栏 ──
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.searchBox = SearchLineEdit(self.widget)
        self.searchBox.setPlaceholderText(tr("筛选 PR 标题/作者，或输入 #编号 / GitHub PR 链接"))
        self.searchBox.textChanged.connect(self._render_pr_list)
        self.searchBox.searchSignal.connect(self._on_search_submit)

        self.addRefButton = PushButton(tr("添加编号"), self.widget)
        self.addRefButton.clicked.connect(self._on_add_ref_clicked)

        self.refreshButton = ToolButton(UiIcon.REFRESH, self.widget)
        self.refreshButton.setToolTip(tr("刷新 Open PR 列表"))
        self.refreshButton.clicked.connect(self.load_open_prs)

        toolbar.addWidget(self.searchBox, 1)
        toolbar.addWidget(self.addRefButton)
        toolbar.addWidget(self.refreshButton)
        self.viewLayout.addLayout(toolbar)

        # ── 状态条与细进度条 ──
        self.statusStrip = NoticeStrip(self.widget, kind="info")
        self.statusStrip.setText(tr("正在等待拉取 Open PR 列表…"))
        self.viewLayout.addWidget(self.statusStrip)

        self.progressBar = IndeterminateProgressBar(self.widget)
        self.progressBar.setVisible(False)
        self.viewLayout.addWidget(self.progressBar)

        # ── 左右双栏主体（6:4） ──
        body = QHBoxLayout()
        body.setSpacing(14)

        left_col = QVBoxLayout()
        left_col.setSpacing(6)
        self.leftHeader = StrongBodyLabel(tr("Open PR 列表"), self.widget)
        left_col.addWidget(self.leftHeader)
        self.leftScroll, self.leftContainer, self.leftLayout = _make_clean_scroll(self.widget)
        self.leftEmptyLabel = secondary(BodyLabel(tr("暂无匹配的 PR"), self.leftContainer))
        self.leftEmptyLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.leftEmptyLabel.setVisible(False)
        self.leftLayout.insertWidget(0, self.leftEmptyLabel)
        left_col.addWidget(self.leftScroll, 1)

        divider = QFrame(self.widget)
        divider.setFixedWidth(1)
        bc = border_color()
        divider.setStyleSheet(f"background: rgba({bc.red()}, {bc.green()}, {bc.blue()}, {bc.alpha()});")

        right_col = QVBoxLayout()
        right_col.setSpacing(6)
        right_header = QHBoxLayout()
        self.selectedHeader = StrongBodyLabel(tr("已选 PR (0)"), self.widget)
        self.clearButton = LinkButton(tr("清空"), self.widget, size=12)
        self.clearButton.clicked.connect(self._clear_selected)
        right_header.addWidget(self.selectedHeader)
        right_header.addStretch(1)
        right_header.addWidget(self.clearButton)
        right_col.addLayout(right_header)

        self.rightScroll, self.rightContainer, self.rightLayout = _make_clean_scroll(self.widget)
        self._scroll = self.leftScroll
        right_col.addWidget(self.rightScroll, 1)

        body.addLayout(left_col, 6)
        body.addWidget(divider)
        body.addLayout(right_col, 4)
        self.viewLayout.addLayout(body, 1)

        # ── 底部操作栏 ──
        self.viewLayout.addWidget(Divider(self.widget))
        footer = QHBoxLayout()
        footer.setSpacing(8)

        self.rollbackButton = PushButton(tr("还原原版"), self.widget)
        self.rollbackButton.clicked.connect(self._on_rollback_clicked)
        footer.addWidget(self.rollbackButton)

        footer.addStretch(1)

        self.checkButton = PushButton(tr("检测冲突"), self.widget)
        self.checkButton.clicked.connect(lambda: self.run_preview(auto_apply=False))

        self.cancelButton = PushButton(tr("取消"), self.widget)
        self.cancelButton.clicked.connect(self.reject)

        self.applyButton = PrimaryPushButton(tr("融合并应用"), self.widget)
        style_primary(self.applyButton)
        self.applyButton.clicked.connect(self._on_apply_clicked)

        footer.addWidget(self.checkButton)
        footer.addWidget(self.cancelButton)
        footer.addWidget(self.applyButton)
        self.viewLayout.addLayout(footer)

        self._update_rollback_visibility()

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self._busy = busy
        self.progressBar.setVisible(busy)
        if busy:
            self.progressBar.start()
            if message:
                self.statusStrip.setKind("info")
                self.statusStrip.setText(message)
        else:
            self.progressBar.stop()
        self.refreshButton.setEnabled(not busy)
        self.addRefButton.setEnabled(not busy)
        self._update_buttons()

    def _track_worker(self, worker: QThread) -> None:
        self._active_workers.append(worker)
        worker.finished.connect(lambda: self._cleanup_worker(worker))
        worker.start()

    def _cleanup_worker(self, worker: QThread) -> None:
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()

    def _update_rollback_visibility(self) -> None:
        state = self.manager.get_state()
        self.rollbackButton.setVisible(bool(state and (state.active or state.files)))

    def _update_buttons(self) -> None:
        has_sel = bool(self._selected_numbers)
        plan_matches = bool(self._last_plan and self._last_plan_key == tuple(sorted(self._selected_numbers)))
        self.checkButton.setEnabled(not self._busy and has_sel)
        self.clearButton.setVisible(has_sel)
        self.rollbackButton.setEnabled(not self._busy)
        if plan_matches and not self._last_plan.ok:
            self.applyButton.setEnabled(False)
        else:
            self.applyButton.setEnabled(not self._busy and has_sel)

    def load_open_prs(self) -> None:
        if self._busy:
            return
        self._is_cancelled = False
        self._set_busy(True, tr("正在从 GitHub 获取 Open PR 列表…"))
        worker = _PRListWorker(self.client, self)
        worker.loaded.connect(self._on_prs_loaded)
        worker.failed.connect(self._on_load_failed)
        self._track_worker(worker)

    def _on_prs_loaded(self, prs: list[PRSummary]) -> None:
        for pr in prs:
            self._all_prs[pr.number] = pr
        # Keep manually added PRs at top, followed by fetched list order
        fetched_nums = [pr.number for pr in prs]
        existing_manual = [n for n in self._ordered_pr_numbers if n not in fetched_nums]
        self._ordered_pr_numbers = existing_manual + fetched_nums

        self._set_busy(False)
        self.statusStrip.setKind("success" if prs else "info")
        self.statusStrip.setText(
            tr("已加载 {count} 个 Open PR，勾选后可进行冲突检测与批量融合。").format(count=len(prs))
            if prs
            else tr("当前仓库没有 Open PR，你也可以在上方输入 PR 编号手动添加。")
        )
        self._render_pr_list()

    def _on_load_failed(self, error_msg: str) -> None:
        self._set_busy(False)
        self.statusStrip.setKind("error")
        self.statusStrip.setText(error_msg)

    def _on_search_submit(self, text: str) -> None:
        pr_num = parse_pr_reference(text)
        if pr_num is not None:
            self._fetch_and_select_pr(pr_num)

    def _on_add_ref_clicked(self) -> None:
        text = self.searchBox.text().strip()
        pr_num = parse_pr_reference(text)
        if pr_num is None:
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(tr("请输入有效的 PR 编号（如 1750 / #1750）或 GitHub PR 链接。"))
            return
        self._fetch_and_select_pr(pr_num)

    def _fetch_and_select_pr(self, pr_num: int) -> None:
        if pr_num in self._all_prs:
            if pr_num not in self._selected_numbers:
                self._selected_numbers.append(pr_num)
                self._invalidate_plan()
            self._inspected_number = pr_num
            self._render_pr_list()
            self._update_selected_panel()
            return

        if self._busy:
            return
        self._is_cancelled = False
        self._set_busy(True, tr("正在查询 PR #{number}…").format(number=pr_num))
        worker = _PRFetchOneWorker(self.client, pr_num, self)
        worker.loaded.connect(self._on_single_pr_loaded)
        worker.failed.connect(self._on_load_failed)
        self._track_worker(worker)

    def _on_single_pr_loaded(self, pr: PRSummary) -> None:
        self._set_busy(False)
        self._all_prs[pr.number] = pr
        if pr.number not in self._ordered_pr_numbers:
            self._ordered_pr_numbers.insert(0, pr.number)
        if pr.number not in self._selected_numbers:
            self._selected_numbers.append(pr.number)
            self._invalidate_plan()
        self._inspected_number = pr.number

        if pr.state != "open":
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(
                tr("PR #{number} 当前状态为 {state}（非 Open），仍已加入列表供核对。").format(
                    number=pr.number,
                    state=pr.state,
                )
            )
        else:
            self.statusStrip.setKind("success")
            self.statusStrip.setText(tr("已添加 PR #{number}。").format(number=pr.number))

        self.searchBox.blockSignals(True)
        self.searchBox.clear()
        self.searchBox.blockSignals(False)
        self._render_pr_list()
        self._update_selected_panel()

    def _badge_for_pr(self, pr_num: int) -> str:
        plan = self._last_plan
        if plan and self._last_plan_key == tuple(sorted(self._selected_numbers)) and pr_num in self._selected_numbers:
            if any(pr_num in c.pr_numbers for c in plan.conflicts):
                return tr("冲突")
            if plan.ok:
                return tr("通过")
        if pr_num in self._active_pr_numbers:
            return tr("已融合")
        return ""

    def _render_pr_list(self) -> None:
        for row in self._rows.values():
            self.leftLayout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self._rows.clear()

        query = self.searchBox.text().strip().lower()
        ref_num = parse_pr_reference(query) if query else None
        shown = 0

        for num in self._ordered_pr_numbers:
            pr = self._all_prs.get(num)
            if pr is None:
                continue
            if query:
                matched = (
                    (ref_num is not None and pr.number == ref_num)
                    or query in str(pr.number)
                    or query in pr.title.lower()
                    or query in pr.author.lower()
                )
                if not matched:
                    continue
            row = PRListRow(
                pr,
                checked=num in self._selected_numbers,
                badge_text=self._badge_for_pr(num),
                parent=self.leftContainer,
            )
            row.toggled.connect(self._on_pr_toggled)
            row.inspected.connect(self._on_pr_inspected)
            self._rows[num] = row
            self.leftLayout.insertWidget(shown, row)
            shown += 1

        self.leftEmptyLabel.setVisible(shown == 0)
        self._update_buttons()

    def _on_pr_toggled(self, pr_num: int, checked: bool) -> None:
        if checked and pr_num not in self._selected_numbers:
            self._selected_numbers.append(pr_num)
            self._invalidate_plan()
        elif not checked and pr_num in self._selected_numbers:
            self._selected_numbers.remove(pr_num)
            self._invalidate_plan()
        self._inspected_number = pr_num
        self._update_selected_panel()
        self._update_buttons()

    def _on_pr_inspected(self, pr_num: int) -> None:
        self._inspected_number = pr_num
        self._update_selected_panel()

    def _clear_selected(self) -> None:
        self._selected_numbers.clear()
        self._invalidate_plan()
        for row in self._rows.values():
            row.setCheckedSilently(False)
        self._update_selected_panel()
        self._update_buttons()

    def _remove_selected_pr(self, pr_num: int) -> None:
        if pr_num in self._selected_numbers:
            self._selected_numbers.remove(pr_num)
        if pr_num in self._rows:
            self._rows[pr_num].setCheckedSilently(False)
        self._invalidate_plan()
        self._render_pr_list()
        self._update_selected_panel()
        self._update_buttons()

    def _invalidate_plan(self) -> None:
        self._last_plan = None
        self._last_bundles = []
        self._last_plan_key = ()

    def _clear_right_panel(self) -> None:
        while self.rightLayout.count() > 1:
            item = self.rightLayout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _update_selected_panel(self) -> None:
        self.selectedHeader.setText(tr("已选 PR ({count})").format(count=len(self._selected_numbers)))
        self._clear_right_panel()

        # 已选列表
        for num in self._selected_numbers:
            pr = self._all_prs.get(num)
            if pr is None:
                continue
            card = CardWidget(self.rightContainer)
            card.setBorderRadius(6)
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 6, 8, 6)
            row.setSpacing(6)
            lbl = ElidedLabel(card, size=12)
            lbl.setFullText(f"#{pr.number}  {pr.title}")
            lbl.setToolTip(f"#{pr.number} {pr.title}")
            row.addWidget(lbl, 1)

            open_link = LinkButton(tr("打开"), card, size=11)
            open_link.clicked.connect(lambda _=False, url=pr.html_url: QDesktopServices.openUrl(QUrl(url)))
            row.addWidget(open_link)

            rm_btn = LinkButton(tr("移除"), card, size=11)
            rm_btn.clicked.connect(lambda _=False, n=pr.number: self._remove_selected_pr(n))
            row.addWidget(rm_btn)
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, card)

        # 预检结果展示
        plan = self._last_plan
        if plan and self._last_plan_key == tuple(sorted(self._selected_numbers)):
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, Divider(self.rightContainer))
            if not plan.ok:
                hdr = StrongBodyLabel(
                    tr("发现 {count} 处冲突或限制").format(count=len(plan.conflicts)),
                    self.rightContainer,
                )
                self.rightLayout.insertWidget(self.rightLayout.count() - 1, hdr)
                for conflict in plan.conflicts:
                    c_card = CardWidget(self.rightContainer)
                    c_card.setBorderRadius(6)
                    c_lay = QVBoxLayout(c_card)
                    c_lay.setContentsMargins(10, 8, 10, 8)
                    c_lay.setSpacing(4)
                    kind_label = {
                        "base_conflict": tr("与当前版本冲突"),
                        "pr_conflict": tr("PR 之间冲突"),
                        "unsupported": tr("当前模式不支持"),
                        "security": tr("安全策略拦截"),
                        "syntax_error": tr("融合后语法错误"),
                    }.get(conflict.kind, tr("冲突"))
                    title = CaptionLabel(f"[{kind_label}] {conflict.filename}", c_card)
                    c_lay.addWidget(title)
                    desc = secondary(CaptionLabel(conflict.reason, c_card))
                    desc.setWordWrap(True)
                    c_lay.addWidget(desc)
                    if conflict.pr_numbers:
                        btn_row = QHBoxLayout()
                        btn_row.addStretch(1)
                        for pnum in conflict.pr_numbers:
                            if pnum in self._selected_numbers:
                                rm = LinkButton(tr("移除 #{num}").format(num=pnum), c_card, size=11)
                                rm.clicked.connect(lambda _=False, n=pnum: self._remove_selected_pr(n))
                                btn_row.addWidget(rm)
                        c_lay.addLayout(btn_row)
                    self.rightLayout.insertWidget(self.rightLayout.count() - 1, c_card)
            else:
                hdr = StrongBodyLabel(
                    tr("预检通过：将变更 {count} 个文件").format(count=len(plan.actions)),
                    self.rightContainer,
                )
                self.rightLayout.insertWidget(self.rightLayout.count() - 1, hdr)
                for warn in plan.warnings:
                    w_lbl = secondary(CaptionLabel("⚠ " + warn, self.rightContainer))
                    w_lbl.setWordWrap(True)
                    self.rightLayout.insertWidget(self.rightLayout.count() - 1, w_lbl)
                for act in plan.actions:
                    tag = tr(_ACTION_LABELS.get(act.action, act.action))
                    f_lbl = CaptionLabel(f"[{tag}] {act.filename}", self.rightContainer)
                    f_lbl.setWordWrap(True)
                    self.rightLayout.insertWidget(self.rightLayout.count() - 1, f_lbl)
                if plan.skipped_files:
                    s_lbl = secondary(CaptionLabel(
                        tr("已安全跳过 {count} 个非运行时文件（测试、文档、配置等）。").format(
                            count=len(plan.skipped_files)
                        ),
                        self.rightContainer,
                    ))
                    s_lbl.setWordWrap(True)
                    self.rightLayout.insertWidget(self.rightLayout.count() - 1, s_lbl)
            return

        # 未预检时显示高亮 PR 摘要或简洁引导
        if self._inspected_number is not None and self._inspected_number in self._all_prs:
            pr = self._all_prs[self._inspected_number]
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, Divider(self.rightContainer))
            hdr = StrongBodyLabel(f"PR #{pr.number}", self.rightContainer)
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, hdr)
            t_lbl = BodyLabel(pr.title, self.rightContainer)
            t_lbl.setWordWrap(True)
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, t_lbl)
            if pr.body.strip():
                snippet = pr.body.strip()[:260] + ("…" if len(pr.body.strip()) > 260 else "")
                b_lbl = secondary(CaptionLabel(snippet, self.rightContainer))
                b_lbl.setWordWrap(True)
                self.rightLayout.insertWidget(self.rightLayout.count() - 1, b_lbl)
            link = LinkButton(tr("在 GitHub 上查看此 PR ›"), self.rightContainer, size=12)
            link.clicked.connect(lambda _=False, url=pr.html_url: QDesktopServices.openUrl(QUrl(url)))
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, link)
        elif not self._selected_numbers:
            hint = secondary(BodyLabel(
                tr("在左侧勾选 1 个或多个互不冲突的 PR，点击「检测冲突」预览融合结果。"),
                self.rightContainer,
            ))
            hint.setWordWrap(True)
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, hint)

    def run_preview(self, *, auto_apply: bool = False) -> None:
        if self._busy or not self._selected_numbers:
            return
        selected = [self._all_prs[n] for n in sorted(self._selected_numbers) if n in self._all_prs]
        if not selected:
            return
        self._is_cancelled = False
        self._set_busy(True, tr("正在拉取补丁并执行冲突预检…"))
        worker = _PRPreviewWorker(self.client, self.manager, selected, auto_apply=auto_apply, parent=self)
        worker.completed.connect(self._on_preview_completed)
        worker.failed.connect(self._on_preview_failed)
        self._track_worker(worker)

    def _on_preview_completed(self, plan: MergePlanResult, bundles: list[PRPatchBundle], auto_apply: bool) -> None:
        self._set_busy(False)
        self._last_plan = plan
        self._last_bundles = bundles
        self._last_plan_key = tuple(sorted(self._selected_numbers))
        if plan.ok:
            self.statusStrip.setKind("success")
            self.statusStrip.setText(
                tr("冲突检测通过：{prs} 个 PR 可安全融合，共涉及 {files} 个文件。").format(
                    prs=len(plan.selected_prs),
                    files=len(plan.actions),
                )
            )
        else:
            self.statusStrip.setKind("error")
            self.statusStrip.setText(
                tr("检测到 {count} 处冲突或限制，请移除冲突项后重试。").format(count=len(plan.conflicts))
            )
        self._render_pr_list()
        self._update_selected_panel()
        self._update_buttons()

        if auto_apply and plan.ok:
            self._confirm_and_apply()

    def _on_preview_failed(self, error_msg: str) -> None:
        self._set_busy(False)
        self.statusStrip.setKind("error")
        self.statusStrip.setText(tr("预检失败：{error}").format(error=error_msg))

    def _on_apply_clicked(self) -> None:
        if self._busy or not self._selected_numbers:
            return
        blocked = is_merge_blocked_by_runtime(self.parentWidget())
        if blocked:
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(blocked)
            return

        current_key = tuple(sorted(self._selected_numbers))
        if not self._last_plan or self._last_plan_key != current_key:
            self.run_preview(auto_apply=True)
            return
        if not self._last_plan.ok:
            self.statusStrip.setKind("error")
            self.statusStrip.setText(tr("存在未解决的冲突，无法应用融合。"))
            return
        self._confirm_and_apply()

    def _confirm_and_apply(self) -> None:
        plan = self._last_plan
        if plan is None or not plan.ok:
            return
        pr_list = "、".join(f"#{n}" for n in plan.selected_prs)
        confirm = MessageBox(
            tr("确认融合并应用 PR 更新"),
            tr("即将把 {prs} 融合到当前版本（{count} 个文件变更）。应用后需要重新启动小助手才能生效，你随时可以点击「还原原版」恢复。").format(
                prs=pr_list,
                count=len(plan.actions),
            ),
            self,
        )
        confirm.yesButton.setText(tr("确认融合"))
        confirm.cancelButton.setText(tr("取消"))
        if not confirm.exec():
            return

        self._set_busy(True, tr("正在写入融合结果…"))
        worker = _PRApplyWorker(self.client, self.manager, self._last_bundles, plan, parent=self)
        worker.applied.connect(self._on_applied)
        worker.failed.connect(self._on_apply_failed)
        self._track_worker(worker)

    def _on_applied(self, state: PRMergeState) -> None:
        self._set_busy(False)
        self._active_pr_numbers = set(state.pr_numbers)
        self._update_rollback_visibility()
        self.statusStrip.setKind("success")
        self.statusStrip.setText(tr("融合完成，重新启动小助手后生效。"))
        self._render_pr_list()
        self.stateChanged.emit()
        prompt_restart_after_pr_change(
            self.parentWidget(),
            tr("PR 融合已应用"),
            tr("已成功融合 {count} 个 PR。请重新启动小助手以使更改生效。").format(count=len(state.pr_numbers)),
        )

    def _on_apply_failed(self, error_msg: str) -> None:
        self._set_busy(False)
        self.statusStrip.setKind("error")
        self.statusStrip.setText(error_msg)

    def _on_rollback_clicked(self) -> None:
        if self._busy:
            return
        blocked = is_merge_blocked_by_runtime(self.parentWidget())
        if blocked:
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(blocked)
            return

        confirm = MessageBox(
            tr("确认还原为原版"),
            tr("将移除当前已融合的 PR 补丁并恢复修改前的文件。还原完成后需要重新启动小助手才能生效。"),
            self,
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
                self,
            )
            force_confirm.yesButton.setText(tr("强制还原"))
            force_confirm.cancelButton.setText(tr("取消"))
            if not force_confirm.exec():
                return
            try:
                self.manager.rollback(force=True)
            except Exception as force_exc:
                self.statusStrip.setKind("error")
                self.statusStrip.setText(str(force_exc))
                return
        except Exception as exc:
            self.statusStrip.setKind("error")
            self.statusStrip.setText(str(exc))
            return

        self._active_pr_numbers.clear()
        self._invalidate_plan()
        self._update_rollback_visibility()
        self.statusStrip.setKind("success")
        self.statusStrip.setText(tr("已还原为原版，重新启动小助手后生效。"))
        self._render_pr_list()
        self._update_selected_panel()
        self.stateChanged.emit()
        prompt_restart_after_pr_change(
            self.parentWidget(),
            tr("已还原为原版"),
            tr("所有已融合的 PR 变更已撤销。请重新启动小助手以使还原完全生效。"),
        )

    def done(self, code):
        self._is_cancelled = True
        for worker in list(self._active_workers):
            worker.requestInterruption()
            worker.wait(1500)
        super().done(code)
