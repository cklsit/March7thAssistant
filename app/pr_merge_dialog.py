"""PR 融合更新工作台对话框。

特性：
- 左栏使用虚拟化 QListView + QStyledItemDelegate 绘制 PR 列表，滚动丝滑不卡顿；
- 支持标题/编号搜索、作者筛选、更新日期筛选与一键重置；
- 默认以 PR 为准直接融合：遇到与正式版或前序 PR 冲突的文件将使用 PR 版本覆盖并明确标注风险；
- 所有网络请求、补丁拉取与写入均在后台 QThread 执行，不阻塞主界面。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QRectF,
    QSize,
    QThread,
    QUrl,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QListView,
    QScrollArea,
    QStyledItemDelegate,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    IndeterminateProgressBar,
    MessageBox,
    MessageBoxBase,
    PrimaryPushButton,
    PushButton,
    SearchLineEdit,
    StrongBodyLabel,
    SubtitleLabel,
    ToolButton,
    isDarkTheme,
    themeColor,
)

from app.card.pr_merge_setting_card import is_merge_blocked_by_runtime, prompt_restart_after_pr_change
from app.common.icon import UiIcon
from app.common.scroll_dialog import SplitFadeDialogMixin, available_host_size
from app.components.pill_label import PillLabel, pill_colors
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

_DATE_FILTER_OPTIONS = (
    ("全部日期", None),
    ("24 小时内", 1),
    ("近 3 天", 3),
    ("近 7 天", 7),
    ("近 30 天", 30),
)

_ROW_HEIGHT = 66
_CHECK_HIT_WIDTH = 44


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


def _parse_updated_age_days(iso_text: str) -> float | None:
    if not iso_text:
        return None
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        delta = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
        return delta / 86400.0
    except ValueError:
        return None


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


class _PRPrepareWorker(QThread):
    completed = Signal(object, list)  # (MergePlanResult, list[PRPatchBundle])
    failed = Signal(str)

    def __init__(
        self,
        client: GitHubPRClient,
        manager: PRMergeManager,
        selected_prs: list[PRSummary],
        parent=None,
    ):
        super().__init__(parent)
        self.client = client
        self.manager = manager
        self.selected_prs = list(selected_prs)

    def run(self):
        try:
            bundles: list[PRPatchBundle] = []
            for pr in self.selected_prs:
                if self.isInterruptionRequested():
                    return
                bundles.append(self.client.get_pr_bundle(pr))
            if self.isInterruptionRequested():
                return
            plan = self.manager.preview_merge(bundles, client=self.client, conflict_policy="prefer_pr")
            if not self.isInterruptionRequested():
                self.completed.emit(plan, bundles)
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


class _PRListModel(QAbstractListModel):
    """虚拟化 Open PR 列表数据模型。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[PRSummary] = []
        self._selected: set[int] = set()
        self._active: set[int] = set()
        self._inspected: int | None = None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        pr = self._items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return pr
        if role == Qt.ItemDataRole.DisplayRole:
            return f"#{pr.number} {pr.title}"
        if role == Qt.ItemDataRole.CheckStateRole:
            return Qt.CheckState.Checked if pr.number in self._selected else Qt.CheckState.Unchecked
        return None

    def pr_at(self, row: int) -> PRSummary | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_of(self, pr_number: int) -> int:
        for idx, pr in enumerate(self._items):
            if pr.number == pr_number:
                return idx
        return -1

    def set_prs(self, prs: list[PRSummary]) -> None:
        self.beginResetModel()
        self._items = list(prs)
        self.endResetModel()

    def set_selected_numbers(self, numbers: set[int]) -> None:
        self._selected = set(numbers)
        if self._items:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._items) - 1, 0),
                [Qt.ItemDataRole.CheckStateRole],
            )

    def set_active_numbers(self, numbers: set[int]) -> None:
        self._active = set(numbers)
        if self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0))

    def set_inspected(self, pr_number: int | None) -> None:
        old = self._inspected
        self._inspected = pr_number
        for num in (old, pr_number):
            if num is not None:
                row = self.row_of(num)
                if row >= 0:
                    idx = self.index(row, 0)
                    self.dataChanged.emit(idx, idx)

    def is_selected(self, pr_number: int) -> bool:
        return pr_number in self._selected

    def is_active(self, pr_number: int) -> bool:
        return pr_number in self._active

    def is_inspected(self, pr_number: int) -> bool:
        return self._inspected == pr_number


class _PRItemDelegate(QStyledItemDelegate):
    """高性能 QPainter 卡片式绘制代理（无子控件创建开销）。"""

    def __init__(self, model: _PRListModel, parent=None):
        super().__init__(parent)
        self._model = model
        self._hover_row: int = -1

    def set_hover_row(self, row: int, view: QListView) -> None:
        if row == self._hover_row:
            return
        old = self._hover_row
        self._hover_row = row
        for target_row in (old, row):
            if 0 <= target_row < self._model.rowCount():
                view.update(self._model.index(target_row, 0))

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, _ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        pr: PRSummary | None = index.data(Qt.ItemDataRole.UserRole)
        if pr is None:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        dark = isDarkTheme()
        row = index.row()
        hovered = row == self._hover_row
        inspected = self._model.is_inspected(pr.number)
        checked = self._model.is_selected(pr.number)
        accent = themeColor()

        card_rect = QRectF(option.rect).adjusted(1, 3, -5, -3)
        if dark:
            bg = QColor(255, 255, 255, 20 if hovered else 13)
            border = QColor(accent.red(), accent.green(), accent.blue(), 150) if inspected else QColor(255, 255, 255, 28 if hovered else 16)
            text_primary = QColor(242, 242, 242)
            text_secondary = QColor(186, 186, 186)
        else:
            bg = QColor(255, 255, 255, 245 if hovered else 210)
            border = QColor(accent.red(), accent.green(), accent.blue(), 170) if inspected else QColor(0, 0, 0, 32 if hovered else 18)
            text_primary = QColor(28, 28, 28)
            text_secondary = QColor(102, 102, 102)

        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(card_rect, 8, 8)

        # 左侧复选框
        box_size = 18.0
        box_rect = QRectF(
            card_rect.left() + 12,
            card_rect.center().y() - box_size / 2,
            box_size,
            box_size,
        )
        if checked:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawRoundedRect(box_rect, 5, 5)
            check_color = QColor(25, 25, 25) if dark and accent.lightness() > 160 else QColor(255, 255, 255)
            painter.setPen(QPen(check_color, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawLine(box_rect.left() + 4.5, box_rect.top() + 9.2, box_rect.left() + 7.8, box_rect.top() + 12.6)
            painter.drawLine(box_rect.left() + 7.8, box_rect.top() + 12.6, box_rect.left() + 13.5, box_rect.top() + 5.6)
        else:
            cb_border = QColor(255, 255, 255, 110 if hovered else 80) if dark else QColor(0, 0, 0, 110 if hovered else 80)
            painter.setPen(QPen(cb_border, 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(box_rect, 5, 5)

        content_left = box_rect.right() + 12
        content_right = card_rect.right() - 12

        # 右侧状态胶囊（「已融合」优先，其次「草稿」）
        badge_text = ""
        if self._model.is_active(pr.number):
            badge_text = tr("已融合")
        elif pr.draft:
            badge_text = tr("草稿")

        font = option.font
        if badge_text:
            badge_font = painter.font()
            badge_font.setPixelSize(11)
            painter.setFont(badge_font)
            b_width = painter.fontMetrics().horizontalAdvance(badge_text) + 14
            b_height = 20.0
            b_rect = QRectF(content_right - b_width, card_rect.top() + 9, b_width, b_height)
            b_text_color, b_bg_color, b_border_color = pill_colors(dark)
            painter.setPen(QPen(b_border_color, 1.0))
            painter.setBrush(b_bg_color)
            painter.drawRoundedRect(b_rect, 10, 10)
            painter.setPen(b_text_color)
            painter.drawText(b_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
            title_right = b_rect.left() - 8
        else:
            title_right = content_right

        # 编号 + 标题（第一行）
        num_text = f"#{pr.number}"
        num_font = painter.font()
        num_font.setPixelSize(12)
        painter.setFont(num_font)
        num_w = painter.fontMetrics().horizontalAdvance(num_text)
        top_y = card_rect.top() + 8
        row_h = 22
        painter.setPen(text_secondary)
        painter.drawText(QRectF(content_left, top_y, num_w + 4, row_h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, num_text)

        title_font = font
        title_font.setPixelSize(13)
        painter.setFont(title_font)
        title_left = content_left + num_w + 8
        title_avail = max(20, int(title_right - title_left))
        elided_title = painter.fontMetrics().elidedText(pr.title or f"PR #{pr.number}", Qt.TextElideMode.ElideRight, title_avail)
        painter.setPen(text_primary)
        painter.drawText(QRectF(title_left, top_y, title_avail, row_h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided_title)

        # 元信息行：@作者 · 相对时间
        meta_font = painter.font()
        meta_font.setPixelSize(12)
        painter.setFont(meta_font)
        rel_time = _format_relative_time(pr.updated_at)
        meta = f"@{pr.author}" + (f" · {rel_time}" if rel_time else "")
        meta_avail = max(20, int(content_right - content_left))
        elided_meta = painter.fontMetrics().elidedText(meta, Qt.TextElideMode.ElideRight, meta_avail)
        painter.setPen(text_secondary)
        painter.drawText(QRectF(content_left, top_y + 22, meta_avail, 18), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided_meta)

        painter.restore()

    def helpEvent(self, event, view, option, index) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            pr: PRSummary | None = index.data(Qt.ItemDataRole.UserRole)
            if pr is not None:
                rel = _format_relative_time(pr.updated_at)
                tip = f"#{pr.number} {pr.title}\n@{pr.author}" + (f" · {rel}" if rel else "")
                QToolTip.showText(event.globalPos(), tip, view)
                return True
        return super().helpEvent(event, view, option, index)


class _PRListView(QListView):
    """高性能无边框透明虚拟化列表，支持复选框热区点击与悬停行跟踪。"""

    prToggled = Signal(int, bool)
    prInspected = Signal(int)

    def __init__(self, model: _PRListModel, parent=None):
        super().__init__(parent)
        self.setModel(model)
        self._pr_model = model
        self._delegate = _PRItemDelegate(model, self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(18)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setStyleSheet("QListView{background: transparent; border: none; outline: none;}")
        self.viewport().setObjectName("prListViewport")
        self.viewport().setStyleSheet("#prListViewport{background: transparent;}")

    def mouseMoveEvent(self, event):
        idx = self.indexAt(event.position().toPoint())
        self._delegate.set_hover_row(idx.row() if idx.isValid() else -1, self)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._delegate.set_hover_row(-1, self)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                pr = self._pr_model.pr_at(idx.row())
                if pr is not None:
                    if pos.x() <= _CHECK_HIT_WIDTH:
                        self.prToggled.emit(pr.number, not self._pr_model.is_selected(pr.number))
                    else:
                        self.prInspected.emit(pr.number)
                    return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self.indexAt(event.position().toPoint())
            if idx.isValid():
                pr = self._pr_model.pr_at(idx.row())
                if pr is not None:
                    self.prToggled.emit(pr.number, not self._pr_model.is_selected(pr.number))
                    return
        super().mouseDoubleClickEvent(event)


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
        self._busy = False

        existing_state = self.manager.get_state()
        self._active_pr_numbers: set[int] = set()
        if existing_state and existing_state.active and not existing_state.is_version_outdated(self.manager.local_version()):
            self._active_pr_numbers = set(existing_state.pr_numbers)

        self._build_ui(parent)
        self.prModel.set_active_numbers(self._active_pr_numbers)
        self._update_selected_panel()
        self._update_buttons()

        if auto_load:
            self.load_open_prs()

    def setShadowEffect(self, blurRadius=24, offset=(0, 6), color=QColor(0, 0, 0, 85)):
        """使用轻量阴影参数，避免滚动列表时整窗大半径模糊重绘卡顿。"""
        super().setShadowEffect(blurRadius=blurRadius, offset=offset, color=color)

    def _fade_targets(self):
        targets = [self.windowMask, self.widget]
        right_scroll = getattr(self, "rightScroll", None)
        if right_scroll is not None and right_scroll.widget() is not None:
            targets.append(right_scroll.widget())
        return targets

    def _build_ui(self, parent) -> None:
        host_w, host_h = available_host_size(parent)
        width = max(760, min(940, host_w - 80))
        height = max(500, min(660, host_h - 60))
        self.widget.setFixedSize(width, height)
        self.buttonGroup.hide()

        self.viewLayout.setContentsMargins(22, 20, 22, 18)
        self.viewLayout.setSpacing(10)

        # ── 顶部标题栏 ──
        header = QHBoxLayout()
        header.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.titleLabel = SubtitleLabel(tr("PR 融合更新"), self.widget)
        mode_note = (
            tr("遇到冲突时将以 PR 版本为准覆盖并标注风险；融合后默认禁用官方更新，可随时还原原版。")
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

        # ── 工具栏第 1 行：标题搜索 / 编号 / 链接 + 刷新 ──
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.searchBox = SearchLineEdit(self.widget)
        self.searchBox.setPlaceholderText(tr("搜索 PR 标题、#编号，或粘贴 GitHub PR 链接"))
        self.searchBox.textChanged.connect(self._apply_filters)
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

        # ── 工具栏第 2 行：作者筛选 + 日期筛选 + 计数 + 重置 ──
        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(8)

        self.authorCombo = ComboBox(self.widget)
        self.authorCombo.setMinimumWidth(160)
        self.authorCombo.addItem(tr("全部作者"), userData=None)
        self.authorCombo.currentIndexChanged.connect(self._apply_filters)

        self.dateCombo = ComboBox(self.widget)
        self.dateCombo.setMinimumWidth(130)
        for label, days in _DATE_FILTER_OPTIONS:
            self.dateCombo.addItem(tr(label), userData=days)
        self.dateCombo.currentIndexChanged.connect(self._apply_filters)

        self.filterCountLabel = secondary(CaptionLabel("", self.widget))
        self.resetFilterButton = LinkButton(tr("重置筛选"), self.widget, size=12)
        self.resetFilterButton.setVisible(False)
        self.resetFilterButton.clicked.connect(self._reset_filters)

        filter_bar.addWidget(self.authorCombo)
        filter_bar.addWidget(self.dateCombo)
        filter_bar.addStretch(1)
        filter_bar.addWidget(self.filterCountLabel)
        filter_bar.addWidget(self.resetFilterButton)
        self.viewLayout.addLayout(filter_bar)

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

        self.prModel = _PRListModel(self.widget)
        self.prListView = _PRListView(self.prModel, self.widget)
        self.prListView.prToggled.connect(self._on_pr_toggled)
        self.prListView.prInspected.connect(self._on_pr_inspected)
        self.leftEmptyLabel = secondary(BodyLabel(tr("暂无匹配的 PR"), self.widget))
        self.leftEmptyLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.leftEmptyLabel.setVisible(False)
        left_col.addWidget(self.prListView, 1)
        left_col.addWidget(self.leftEmptyLabel)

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
        self._scroll = self.rightScroll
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

        self.cancelButton = PushButton(tr("取消"), self.widget)
        self.cancelButton.clicked.connect(self.reject)

        self.applyButton = PrimaryPushButton(tr("融合并应用"), self.widget)
        style_primary(self.applyButton)
        self.applyButton.clicked.connect(self._on_apply_clicked)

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
        count = len(self._selected_numbers)
        has_sel = count > 0
        self.clearButton.setVisible(has_sel)
        self.rollbackButton.setEnabled(not self._busy)
        self.applyButton.setEnabled(not self._busy and has_sel)
        self.applyButton.setText(
            tr("融合并应用 ({count})").format(count=count) if has_sel else tr("融合并应用")
        )

    def _rebuild_author_filter(self) -> None:
        previous_author = self.authorCombo.currentData()
        counts = Counter(pr.author for pr in self._all_prs.values() if pr.author)
        self.authorCombo.blockSignals(True)
        self.authorCombo.clear()
        self.authorCombo.addItem(tr("全部作者"), userData=None)
        for author, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
            self.authorCombo.addItem(f"{author} ({cnt})", userData=author)
        restore_idx = self.authorCombo.findData(previous_author)
        self.authorCombo.setCurrentIndex(restore_idx if restore_idx >= 0 else 0)
        self.authorCombo.blockSignals(False)

    def _reset_filters(self) -> None:
        self.searchBox.blockSignals(True)
        self.searchBox.clear()
        self.searchBox.blockSignals(False)
        self.authorCombo.blockSignals(True)
        self.authorCombo.setCurrentIndex(0)
        self.authorCombo.blockSignals(False)
        self.dateCombo.blockSignals(True)
        self.dateCombo.setCurrentIndex(0)
        self.dateCombo.blockSignals(False)
        self._apply_filters()

    def _apply_filters(self) -> None:
        query = self.searchBox.text().strip().lower()
        ref_num = parse_pr_reference(query) if query else None
        author_filter = self.authorCombo.currentData()
        days_filter = self.dateCombo.currentData()

        filtered: list[PRSummary] = []
        for num in self._ordered_pr_numbers:
            pr = self._all_prs.get(num)
            if pr is None:
                continue
            if author_filter and pr.author != author_filter:
                continue
            if days_filter is not None:
                age = _parse_updated_age_days(pr.updated_at)
                if age is None or age > days_filter:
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
            filtered.append(pr)

        self.prModel.set_prs(filtered)
        self.prModel.set_selected_numbers(set(self._selected_numbers))
        self.prModel.set_inspected(self._inspected_number)

        has_items = len(filtered) > 0
        self.prListView.setVisible(has_items)
        self.leftEmptyLabel.setVisible(not has_items)

        total = len(self._all_prs)
        filters_active = bool(query or author_filter or days_filter is not None)
        self.resetFilterButton.setVisible(filters_active)
        self.filterCountLabel.setText(
            tr("显示 {shown} / {total} 个 PR").format(shown=len(filtered), total=total)
            if total
            else ""
        )
        self._update_buttons()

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
        fetched_nums = [pr.number for pr in prs]
        existing_manual = [n for n in self._ordered_pr_numbers if n not in fetched_nums]
        self._ordered_pr_numbers = existing_manual + fetched_nums

        self._rebuild_author_filter()
        self._set_busy(False)
        self.statusStrip.setKind("success" if prs else "info")
        self.statusStrip.setText(
            tr("已加载 {count} 个 Open PR，勾选后直接点击「融合并应用」。").format(count=len(prs))
            if prs
            else tr("当前仓库没有 Open PR，你也可以在上方输入 PR 编号手动添加。")
        )
        self._apply_filters()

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
            self._apply_filters()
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
        self._rebuild_author_filter()
        self._apply_filters()
        self._update_selected_panel()

    def _on_pr_toggled(self, pr_num: int, checked: bool) -> None:
        if checked and pr_num not in self._selected_numbers:
            self._selected_numbers.append(pr_num)
            self._invalidate_plan()
        elif not checked and pr_num in self._selected_numbers:
            self._selected_numbers.remove(pr_num)
            self._invalidate_plan()
        self._inspected_number = pr_num
        self.prModel.set_selected_numbers(set(self._selected_numbers))
        self.prModel.set_inspected(pr_num)
        self._update_selected_panel()
        self._update_buttons()

    def _on_pr_inspected(self, pr_num: int) -> None:
        self._inspected_number = pr_num
        self.prModel.set_inspected(pr_num)
        self._update_selected_panel()

    def _clear_selected(self) -> None:
        self._selected_numbers.clear()
        self._invalidate_plan()
        self.prModel.set_selected_numbers(set())
        self._update_selected_panel()
        self._update_buttons()

    def _remove_selected_pr(self, pr_num: int) -> None:
        if pr_num in self._selected_numbers:
            self._selected_numbers.remove(pr_num)
        self._invalidate_plan()
        self.prModel.set_selected_numbers(set(self._selected_numbers))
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

        plan = self._last_plan
        if plan and self._last_plan_key == tuple(sorted(self._selected_numbers)):
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, Divider(self.rightContainer))
            if not plan.ok:
                hdr = StrongBodyLabel(
                    tr("发现 {count} 处限制或错误").format(count=len(plan.conflicts)),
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
                        "base_conflict": tr("拉取失败"),
                        "pr_conflict": tr("拉取失败"),
                        "unsupported": tr("当前模式不支持"),
                        "security": tr("安全策略拦截"),
                        "syntax_error": tr("融合后语法错误"),
                    }.get(conflict.kind, tr("无法应用"))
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
                return

            if plan.risks:
                risk_hdr = StrongBodyLabel(
                    tr("风险提示：{count} 个文件将以 PR 版本覆盖").format(count=len(plan.risks)),
                    self.rightContainer,
                )
                self.rightLayout.insertWidget(self.rightLayout.count() - 1, risk_hdr)
                for risk in plan.risks:
                    r_card = CardWidget(self.rightContainer)
                    r_card.setBorderRadius(6)
                    r_lay = QVBoxLayout(r_card)
                    r_lay.setContentsMargins(10, 8, 10, 8)
                    r_lay.setSpacing(3)
                    r_tag = {
                        "override_base": tr("覆盖正式版"),
                        "override_pr": tr("覆盖前序 PR"),
                        "delete_override": tr("按 PR 强制删除"),
                    }.get(risk.kind, tr("覆盖风险"))
                    r_title = CaptionLabel(f"⚠ [{r_tag}] {risk.filename}", r_card)
                    r_lay.addWidget(r_title)
                    r_desc = secondary(CaptionLabel(risk.reason, r_card))
                    r_desc.setWordWrap(True)
                    r_lay.addWidget(r_desc)
                    self.rightLayout.insertWidget(self.rightLayout.count() - 1, r_card)

            hdr = StrongBodyLabel(
                tr("将变更 {count} 个文件").format(count=len(plan.actions)),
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
                tr("在左侧勾选 1 个或多个 PR，点击「融合并应用」。遇冲突文件将直接以 PR 版本为准覆盖并提示风险。"),
                self.rightContainer,
            ))
            hint.setWordWrap(True)
            self.rightLayout.insertWidget(self.rightLayout.count() - 1, hint)

    def _on_apply_clicked(self) -> None:
        if self._busy or not self._selected_numbers:
            return
        blocked = is_merge_blocked_by_runtime(self.parentWidget())
        if blocked:
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(blocked)
            return

        selected = [self._all_prs[n] for n in sorted(self._selected_numbers) if n in self._all_prs]
        if not selected:
            return
        self._is_cancelled = False
        self._set_busy(True, tr("正在拉取 PR 补丁并生成融合计划…"))
        worker = _PRPrepareWorker(self.client, self.manager, selected, parent=self)
        worker.completed.connect(self._on_prepare_completed)
        worker.failed.connect(self._on_prepare_failed)
        self._track_worker(worker)

    def _on_prepare_completed(self, plan: MergePlanResult, bundles: list[PRPatchBundle]) -> None:
        self._set_busy(False)
        self._last_plan = plan
        self._last_bundles = bundles
        self._last_plan_key = tuple(sorted(self._selected_numbers))
        self._update_selected_panel()

        if not plan.ok:
            self.statusStrip.setKind("error")
            self.statusStrip.setText(
                tr("存在 {count} 处安全/模式限制或语法错误，无法融合。").format(count=len(plan.conflicts))
            )
            return

        if plan.risks:
            self.statusStrip.setKind("warning")
            self.statusStrip.setText(
                tr("融合计划已就绪，其中 {count} 个文件存在冲突，将以 PR 版本为准覆盖。").format(
                    count=len(plan.risks)
                )
            )
        else:
            self.statusStrip.setKind("success")
            self.statusStrip.setText(
                tr("融合计划已就绪，共将变更 {count} 个文件。").format(count=len(plan.actions))
            )
        self._confirm_and_apply()

    def _on_prepare_failed(self, error_msg: str) -> None:
        self._set_busy(False)
        self.statusStrip.setKind("error")
        self.statusStrip.setText(tr("拉取或准备失败：{error}").format(error=error_msg))

    def _build_confirm_message(self, plan: MergePlanResult) -> tuple[str, str, str]:
        pr_list = "、".join(f"#{n}" for n in plan.selected_prs)
        base_msg = tr(
            "即将把 {prs} 融合到当前版本（共 {count} 个文件变更）。\n"
            "融合后将默认禁用官方更新，以防被正式版覆盖；你随时可以点击「还原原版」恢复。"
        ).format(prs=pr_list, count=len(plan.actions))

        if not plan.risks:
            return tr("确认融合并应用 PR 更新"), base_msg, tr("确认融合")

        lines = [
            base_msg,
            "",
            tr("⚠ 风险提示：以下 {count} 个文件与正式版或前序 PR 存在冲突，已以 PR 版本为准覆盖，可能带来未预期的兼容性问题：").format(
                count=len(plan.risks)
            ),
        ]
        for risk in plan.risks[:8]:
            lines.append(f"• {risk.filename}（{risk.reason}）")
        if len(plan.risks) > 8:
            lines.append(tr("… 以及另外 {count} 个文件。").format(count=len(plan.risks) - 8))
        return tr("存在覆盖风险，确认融合？"), "\n".join(lines), tr("了解风险，继续融合")

    def _confirm_and_apply(self) -> None:
        plan = self._last_plan
        if plan is None or not plan.ok:
            return
        title, message, yes_text = self._build_confirm_message(plan)
        confirm = MessageBox(title, message, self)
        confirm.yesButton.setText(yes_text)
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
        self.prModel.set_active_numbers(self._active_pr_numbers)
        self._update_rollback_visibility()
        self.statusStrip.setKind("success")
        self.statusStrip.setText(tr("融合完成，重新启动小助手后生效；官方更新已默认禁用。"))
        self.stateChanged.emit()
        prompt_restart_after_pr_change(
            self.parentWidget(),
            tr("PR 融合已应用"),
            tr("已成功融合 {count} 个 PR，并默认禁用官方更新。请重新启动小助手以使更改生效。").format(
                count=len(state.pr_numbers)
            ),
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
            tr("将移除当前已融合的 PR 补丁并恢复修改前的文件，同时恢复常规更新检测。还原完成后需要重新启动小助手才能生效。"),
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
        self.prModel.set_active_numbers(set())
        self._invalidate_plan()
        self._update_rollback_visibility()
        self.statusStrip.setKind("success")
        self.statusStrip.setText(tr("已还原为原版，重新启动小助手后生效。"))
        self._update_selected_panel()
        self.stateChanged.emit()
        prompt_restart_after_pr_change(
            self.parentWidget(),
            tr("已还原为原版"),
            tr("所有已融合的 PR 变更已撤销，常规更新检测已恢复。请重新启动小助手以使还原完全生效。"),
        )

    def done(self, code):
        self._is_cancelled = True
        for worker in list(self._active_workers):
            worker.requestInterruption()
            worker.wait(1500)
        super().done(code)
