"""The Tasks page: a task list beside the selected task's details.

The list groups one-time ("On-demand") tasks and trigger tasks into
sections, each scrolling on its own; they collapse only in the All view.
Every one-time row has its own run button and every trigger row its own
switch, so nothing needs a select-then-start double click; clicking a row
opens its settings. Tabs above the list filter by kind and by the tasks'
``group_name``; the last selected tab is remembered across starts.
"""

import threading
import time

from PySide6.QtCore import QCoreApplication, QEasingCurve, QEvent, QPoint, QPropertyAnimation, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame, QGraphicsDropShadowEffect,
                               QGraphicsOpacityEffect, QHBoxLayout, QHeaderView, QLabel, QMenu,
                               QPushButton, QScrollArea, QSizePolicy, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from ok import Logger, og
from ok.ui.qt.Communicate import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.icons import icon as kit_icon, tinted_icon
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.motion import AnimatedStackedWidget
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.table import Table
from ok.ui.qt.kit.tabs import TabStrip
from ok.ui.qt.kit.theme import set_style_property, theme
from ok.ui.qt.shell.nav_icons import FALLBACK, nav_icon
from ok.ui.qt.shell.run_bar import format_elapsed, game_display_name
from ok.ui.qt.tasks.config_form import ConfigForm
from ok.ui.qt.widget.UpdateConfigWidgetItem import value_to_string
from ok.util.config import Config

logger = Logger.get_logger(__name__)


LIST_WIDTH = 372
ROW_HEIGHT = 58
TRIGGER_LIST_MAX_HEIGHT = 4 * ROW_HEIGHT

KIND_ALL = "all"
KIND_ONETIME = "onetime"
KIND_TRIGGER = "trigger"
GROUP_PREFIX = "group:"
TASK_ROW_MIME = "application/x-ok-task-row"


DRAG_SLIDE_DURATION_MS = 160
DRAG_SETTLE_DURATION_MS = 140


def compute_drag_slot_for_y(slot_ys, row_height: int, ghost_center_y: float) -> int:
    """Return the target visible slot index for a dragged ghost card's vertical center."""
    if not slot_ys:
        return 0
    for idx, top_y in enumerate(slot_ys):
        if ghost_center_y < top_y + row_height * 0.5:
            return idx
    return len(slot_ys) - 1


def displaced_slot_index(orig_idx: int, drag_origin_idx: int, drag_target_idx: int) -> int:
    """Compute where a non-dragged sibling row should slide during a live drag."""
    if drag_target_idx < drag_origin_idx:
        if drag_target_idx <= orig_idx < drag_origin_idx:
            return orig_idx + 1
    elif drag_target_idx > drag_origin_idx:
        if drag_origin_idx < orig_idx <= drag_target_idx:
            return orig_idx - 1
    return orig_idx


def move_to_visible_slot(all_items, dragged_item, visible_items, target_visible_idx: int):
    """Move ``dragged_item`` inside ``all_items`` to occupy ``target_visible_idx`` among ``visible_items``."""
    if dragged_item not in all_items or dragged_item not in visible_items:
        return list(all_items)
    origin_visible_idx = visible_items.index(dragged_item)
    target = max(0, min(target_visible_idx, len(visible_items) - 1))
    if target == origin_visible_idx:
        return list(all_items)
    # Moving down inserts *after* the target slot's current occupant (idx + 1); moving up inserts *before* it.
    insert_idx = target + 1 if target > origin_visible_idx else target
    return compute_reordered_list(all_items, dragged_item, visible_items, insert_idx)


def task_order_key(task) -> str:
    """Stable identifier for persisting a task's user-defined display order."""
    cls = type(task)
    module = getattr(cls, '__module__', '') or ''
    qualname = getattr(cls, '__qualname__', cls.__name__)
    base = f'{module}.{qualname}' if module else qualname
    if getattr(task, 'is_custom', False):
        return f'{base}:{getattr(task, "name", "")}'
    return base


def apply_saved_order(tasks, saved_keys):
    """Reorder ``tasks`` according to ``saved_keys``, keeping unknown tasks at the end."""
    items = list(tasks)
    if not saved_keys:
        return items
    rank = {key: idx for idx, key in enumerate(saved_keys)}
    fallback_start = len(rank)
    indexed = list(enumerate(items))
    indexed.sort(key=lambda pair: (rank.get(task_order_key(pair[1]), fallback_start + pair[0]), pair[0]))
    return [task for _, task in indexed]


def compute_reordered_list(all_items, dragged_item, visible_items, insert_visible_idx: int):
    """Move ``dragged_item`` inside ``all_items`` based on a drop slot among ``visible_items``.

    Preserves the relative order of hidden (filtered-out) items.
    """
    if dragged_item not in all_items or not visible_items:
        return list(all_items)
    result = list(all_items)
    clamped = max(0, min(insert_visible_idx, len(visible_items)))
    if clamped < len(visible_items):
        anchor = visible_items[clamped]
        if anchor is dragged_item:
            return result
        result.remove(dragged_item)
        target_idx = result.index(anchor)
        result.insert(target_idx, dragged_item)
    else:
        anchor = visible_items[-1]
        if anchor is dragged_item:
            return result
        result.remove(dragged_item)
        target_idx = result.index(anchor) + 1
        result.insert(target_idx, dragged_item)
    return result


def _t(context: str, text: str) -> str:
    return QCoreApplication.translate(context, text)


def _app_tr(text):
    return og.app.tr(text) if og.app is not None and text else (text or "")


# --- task actions -----------------------------------------------------------------

def start_task(task, parent: QWidget) -> None:
    """Run (or resume) a one-time task, confirming its first-run alert once."""

    if task.enabled and task.paused:
        logger.info(f"resume paused task {task}")
        task.unpause()
        return
    if task.first_run_alert and not task.config.get('_first_run_alert'):
        dialog = Dialog(parent, _app_tr('Alert'), _app_tr(task.first_run_alert), ok_text=_app_tr('Confirm'),
                        cancel_text=_app_tr('Cancel'))
        dialog.message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        accepted = dialog.exec()
        dialog.deleteLater()
        if not accepted:
            return
        task.config['_first_run_alert'] = task.first_run_alert
    og.app.start_controller.start(task)


def _start_controller():
    app = getattr(og, 'app', None)
    return getattr(app, 'start_controller', None)


def start_pending(task) -> bool:
    """Whether ``task`` was started and waits for the game to launch."""

    is_pending = getattr(_start_controller(), 'is_task_pending', None)
    return callable(is_pending) and is_pending(task) is True


def task_active(task) -> bool:
    """Whether the task's button should stop it: enabled and not paused, or waiting for the game."""

    return bool(task.enabled and not task.paused) or start_pending(task)


def stop_task(task) -> None:
    controller = _start_controller()
    if start_pending(task):
        controller.cancel_task(task)
    task.disable()
    task.unpause()


def set_trigger_enabled(task, enabled: bool) -> None:
    if enabled:
        threading.Thread(target=task.enable, name="TaskEnable", daemon=True).start()
    else:
        task.disable()


def task_status(task, executor):
    """``(text, tone, tooltip)`` for a one-time task's status pill, or ``None`` when idle."""

    if not task.enabled:
        if start_pending(task):
            tooltip = _t("RunBar", "Launching {name}").format(name=game_display_name(getattr(og, 'config', None)))
            return _t("TasksPage", "Queued"), "accent", tooltip
        return None
    if task.paused:
        return _t("TasksPage", "Paused"), "warning", ""
    if task.running:
        return _t("TaskTab", "Running"), "success", ""
    tooltip = ""
    if waiting_for := executor.waiting_for_task(task):
        tooltip = _t("TaskCard", "Waiting for {task_name} task to be completed").format(
            task_name=_app_tr(waiting_for.name))
    return _t("TasksPage", "Queued"), "accent", tooltip


def _category_tint(source, key, fallback=None):
    config = getattr(og, 'config', None) or {}
    colors = config.get('task_category_colors', {})
    color = colors.get(key, colors.get(fallback))
    if source is None or color is None:
        return source
    qicon = kit_icon(source) if isinstance(source, str) else source
    return tinted_icon(qicon, color)


def task_icon(task, is_trigger=False):
    """A QIcon or bundled icon name for the task, or ``None`` for a monogram."""

    source = getattr(task, 'icon', None)
    if source is None:
        return None
    resolved = nav_icon(source, trim_transparent=True)
    if resolved == FALLBACK:
        return None
    kind = KIND_TRIGGER if is_trigger else KIND_ONETIME
    group = getattr(task, 'group_name', None)
    return _category_tint(resolved, GROUP_PREFIX + group if group else kind, kind)


def task_category_icon(key, fallback=None):
    """Resolve app-provided category artwork, keeping the default kit icons."""

    config = getattr(og, 'config', None) or {}
    if key.startswith(GROUP_PREFIX):
        source = fallback
    else:
        source = config.get('task_category_icons', {}).get(key, fallback)
    resolved = nav_icon(source, trim_transparent=True) if source is not None else None
    return _category_tint(resolved, key)


def split_leading_symbol(name: str):
    """Split a leading emoji or symbol off a task name: ``("📅", "Daily Task")``.

    Apps often prefix task names with an emoji; it becomes the row's tile.
    """

    name = name.strip()
    head, _, rest = name.partition(" ")
    if head and rest and not any(char.isalnum() for char in head):
        return head, rest.strip()
    return None, name


def display_name(task) -> str:
    return split_leading_symbol(_app_tr(task.name))[1]


def monogram(name: str) -> str:
    words = [word for word in name.replace('_', ' ').split() if word]
    if not words:
        return "?"
    if len(words) == 1 or not words[0][:1].isascii():
        return words[0][:2].upper() if words[0][:1].isascii() else words[0][:1]
    return (words[0][0] + words[1][0]).upper()


def visible_tasks(executor, task_manager=None):
    """``(onetime, triggers)`` shown on the page; imported scripts keep their own pages."""

    imported = set()
    if task_manager is not None:
        imported = {entry.get('script_name') for entry in task_manager.imported_scripts.values()}

    def shown(task):
        return getattr(task, 'visible', True) and getattr(task, 'group_name', None) not in imported - {None}

    return [t for t in executor.onetime_tasks if shown(t)], [t for t in executor.trigger_tasks if shown(t)]


def task_groups(tasks):
    """Ordered ``{group_name: group_icon}`` for tasks that declare a group."""

    groups = {}
    for task in tasks:
        name = getattr(task, 'group_name', None)
        if name and name not in groups:
            groups[name] = getattr(task, 'group_icon', None)
    return groups


def matches_filter(task, key: str, is_trigger: bool) -> bool:
    if key == KIND_ALL:
        return True
    if key == KIND_ONETIME:
        return not is_trigger
    if key == KIND_TRIGGER:
        return is_trigger
    if key.startswith(GROUP_PREFIX):
        return getattr(task, 'group_name', None) == key[len(GROUP_PREFIX):]
    return True


# --- list -------------------------------------------------------------------------

class TaskIconTile(QLabel):
    """The task's own icon or monogram, without a background tile."""

    def __init__(self, task, size: int = 36, parent=None, *, is_trigger=False):
        super().__init__(parent)
        self.setObjectName("taskTile")
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._task = task
        self._is_trigger = is_trigger
        self._glyph = round(size * 0.78)
        theme.changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        source = task_icon(self._task, self._is_trigger)
        if source is None:
            symbol, name = split_leading_symbol(_app_tr(self._task.name))
            if symbol:
                font = self.font()
                font.setPixelSize(int(self._glyph * 0.85))
                self.setFont(font)
            self.setText(symbol or monogram(name))
            return
        qicon = source if not isinstance(source, str) else kit_icon(source, "text_secondary")
        self.setPixmap(qicon.pixmap(QSize(self._glyph, self._glyph), self.devicePixelRatioF()))


class TaskRow(QFrame):
    """One task: drag handle, tile, name, description, status and its run button or switch."""

    picked = Signal(object)
    move_requested = Signal(object, str)
    context_menu_requested = Signal(object, QPoint)

    def __init__(self, task, is_trigger: bool, parent=None):
        super().__init__(parent)
        self.task = task
        self.is_trigger = is_trigger
        self._press_global_pos = None
        self._press_local_y = 0.0
        self._dragging = False
        self.setFixedHeight(ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", False)
        self.setProperty("dragging", False)

        self.drag_handle = QLabel("⋮⋮", self)
        self.drag_handle.setObjectName("dragHandle")
        self.drag_handle.setFixedWidth(12)
        self.drag_handle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drag_handle.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.tile = TaskIconTile(task, is_trigger=is_trigger)
        self._name = display_name(task)
        self._description = _app_tr(getattr(task, 'description', '') or '')
        self.name_label = Label(self._name, "strong")
        self.description_label = Label("", "caption")
        # Only hide: showing a widget before it has a parent opens it as a
        # top-level window, which flashes on screen while the page is built.
        if not self._description:
            self.description_label.hide()
        # Elided labels must not ask for their full text width, or the row's
        # button or switch is pushed out of view.
        for label in (self.name_label, self.description_label):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            label.setMinimumWidth(1)
        self.status_pill = Pill("", "neutral")
        self.status_pill.hide()
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(2)
        text.addStretch(1)
        text.addWidget(self.name_label)
        text.addWidget(self.description_label)
        text.addStretch(1)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 10, 0)
        layout.setSpacing(10)
        layout.addWidget(self.drag_handle)
        layout.addWidget(self.tile)
        layout.addLayout(text, 1)
        layout.addWidget(self.status_pill)

        if is_trigger:
            self.switch = Switch()
            self.switch.setToolTip(_app_tr(task.name))
            self.switch.toggled.connect(lambda on: set_trigger_enabled(self.task, on))
            layout.addWidget(self.switch)
            self.action_button = None
        else:
            self.switch = None
            self.action_button = Button(icon="play", variant="secondary", size="small")
            self.action_button.setFixedSize(32, 32)
            self.action_button.clicked.connect(self._on_action)
            layout.addWidget(self.action_button)
        self.refresh()

    def set_selected(self, selected: bool) -> None:
        set_style_property(self, "selected", selected)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide_description()

    def _elide_description(self) -> None:
        for label, text in ((self.name_label, self._name), (self.description_label, self._description)):
            width = max(40, label.width())
            label.setText(QFontMetrics(label.font()).elidedText(text, Qt.TextElideMode.ElideRight, width))
            label.setToolTip(text)

    def refresh(self) -> None:
        task = self.task
        if self.is_trigger:
            if self.switch.isChecked() != bool(task.enabled):
                self.switch.blockSignals(True)
                self.switch.setChecked(bool(task.enabled))
                self.switch.blockSignals(False)
            return
        status = task_status(task, og.executor)
        self.status_pill.setVisible(status is not None)
        if status is not None:
            text, tone, tooltip = status
            self.status_pill.setText(text)
            self.status_pill.set_tone(tone)
            self.status_pill.setToolTip(tooltip)
        running = task_active(task)
        self.action_button.set_icon("stop" if running else "play")
        self.action_button.set_variant("secondary")
        if running:
            self.action_button.setToolTip(_t("TaskCard", "Stop"))
        elif task.enabled and task.paused:
            self.action_button.setToolTip(_t("TaskCard", "Resume"))
        else:
            self.action_button.setToolTip(_t("TaskCard", "Start"))

    def _on_action(self) -> None:
        task = self.task
        if task_active(task):
            stop_task(task)
        else:
            start_task(task, self)
        self.refresh()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_pos = event.globalPosition().toPoint()
            self._press_local_y = float(event.position().y())
            self._dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint()
            container = self.parentWidget()
            if not self._dragging and self._press_global_pos is not None:
                if (gpos - self._press_global_pos).manhattanLength() >= QApplication.startDragDistance():
                    if isinstance(container, _TaskListContainer) and container.begin_drag(self, gpos, self._press_local_y):
                        self._dragging = True
                        return
            elif self._dragging and isinstance(container, _TaskListContainer):
                container.update_drag(gpos)
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        was_dragging = self._dragging
        self._press_global_pos = None
        self._dragging = False
        if was_dragging:
            container = self.parentWidget()
            if isinstance(container, _TaskListContainer):
                container.end_drag(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.picked.emit(self.task)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if self._dragging and event.key() == Qt.Key.Key_Escape:
            self._dragging = False
            self._press_global_pos = None
            container = self.parentWidget()
            if isinstance(container, _TaskListContainer):
                container.cancel_drag()
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:
        self.context_menu_requested.emit(self, event.globalPos())


class _FloatingTaskGhost(QWidget):
    """Elevated floating preview card that follows the cursor during live drag reordering."""

    def __init__(self, pixmap: QPixmap, parent=None):
        super().__init__(parent)
        self._pixmap = pixmap
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(pixmap.deviceIndependentSize().toSize())
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 88))
        self.setGraphicsEffect(shadow)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        surface = QColor(theme.color("surface"))
        surface.setAlpha(242)
        painter.setBrush(surface)
        accent = QColor(theme.color("accent"))
        accent.setAlpha(185)
        painter.setPen(QPen(accent, 1.4))
        painter.drawRoundedRect(rect, 10.0, 10.0)
        painter.drawPixmap(0, 0, self._pixmap)
        painter.end()


class _TaskListContainer(QWidget):
    """Scroll container with 60fps live animated drag-reorder, elevated ghost card, and smooth edge scroll."""

    def __init__(self, section: "TaskSection", parent=None):
        super().__init__(parent)
        self._section = section
        self.setObjectName("scrollContents")
        self._drag_row = None
        self._drag_visible = []
        self._drag_origin_idx = -1
        self._drag_target_idx = -1
        self._slot_ys = []
        self._slot_x = 0
        self._slot_w = 0
        self._grab_offset_y = 0.0
        self._ghost = None
        self._settle_anim = None
        self._row_anims = {}
        self._settling = False
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setInterval(16)
        self._scroll_timer.timeout.connect(self._on_auto_scroll_tick)

    def is_dragging(self) -> bool:
        return self._drag_row is not None

    def begin_drag(self, row: TaskRow, global_pos: QPoint, grab_offset_y: float) -> bool:
        if self._drag_row is not None or self._settling:
            return False
        visible = [r for r in self._section.rows if not r.isHidden()]
        if len(visible) < 2 or row not in visible:
            return False

        self._drag_row = row
        self._drag_visible = list(visible)
        self._drag_origin_idx = visible.index(row)
        self._drag_target_idx = self._drag_origin_idx
        self._slot_ys = [r.y() for r in visible]
        self._slot_x = visible[0].x()
        self._slot_w = visible[0].width()
        self._grab_offset_y = grab_offset_y

        # Render the elevated ghost BEFORE hiding the source row's opacity
        grabbed = row.grab()
        self._ghost = _FloatingTaskGhost(grabbed, self)
        self._ghost.move(row.pos())
        self._ghost.show()
        self._ghost.raise_()

        # Keep source row alive (so Qt preserves mouse grab) while visually invisible
        opacity = QGraphicsOpacityEffect(row)
        opacity.setOpacity(0.0)
        row.setGraphicsEffect(opacity)
        row.setCursor(Qt.CursorShape.ClosedHandCursor)

        self._scroll_timer.start()
        self.update_drag(global_pos)
        self.update()
        return True

    def update_drag(self, global_pos: QPoint) -> None:
        if self._drag_row is None or self._ghost is None or self._settling:
            return
        local_pos = self.mapFromGlobal(global_pos)
        min_y = self._slot_ys[0] - 4
        max_y = self._slot_ys[-1] + 4
        ghost_y = max(min_y, min(max_y, local_pos.y() - self._grab_offset_y))
        self._ghost.move(self._slot_x, int(round(ghost_y)))

        ghost_center = ghost_y + ROW_HEIGHT * 0.5
        new_target = compute_drag_slot_for_y(self._slot_ys, ROW_HEIGHT, ghost_center)
        if new_target != self._drag_target_idx:
            self._drag_target_idx = new_target
            self._animate_siblings()
            self.update()

    def _animate_siblings(self) -> None:
        for orig_idx, row in enumerate(self._drag_visible):
            if row is self._drag_row:
                continue
            slot = displaced_slot_index(orig_idx, self._drag_origin_idx, self._drag_target_idx)
            target_pos = QPoint(self._slot_x, self._slot_ys[slot])
            prev = self._row_anims.pop(row, None)
            if prev is not None:
                prev.stop()
                prev.deleteLater()
            if row.pos() == target_pos:
                continue
            anim = QPropertyAnimation(row, b"pos", self)
            anim.setDuration(DRAG_SLIDE_DURATION_MS)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(row.pos())
            anim.setEndValue(target_pos)
            self._row_anims[row] = anim
            anim.start()

    def _on_auto_scroll_tick(self) -> None:
        if self._drag_row is None or self._settling:
            self._scroll_timer.stop()
            return
        scroll = self._section.scroll
        gpos = QCursor.pos()
        viewport_y = scroll.viewport().mapFromGlobal(gpos).y()
        vh = scroll.viewport().height()
        bar = scroll.verticalScrollBar()
        margin = 36
        delta = 0
        if viewport_y < margin:
            ratio = (margin - max(0, viewport_y)) / margin
            delta = -max(3, int(round(14 * ratio)))
        elif viewport_y > vh - margin:
            ratio = (min(vh, viewport_y) - (vh - margin)) / margin
            delta = max(3, int(round(14 * ratio)))
        if delta != 0:
            old_val = bar.value()
            bar.setValue(old_val + delta)
            if bar.value() != old_val:
                self.update_drag(gpos)

    def end_drag(self, global_pos: QPoint = None, *, animate: bool = True) -> None:
        if self._drag_row is None or self._settling:
            return
        if global_pos is not None:
            self.update_drag(global_pos)
        self._scroll_timer.stop()
        self._settling = True

        target_pos = QPoint(self._slot_x, self._slot_ys[self._drag_target_idx])
        if (not animate) or self._ghost is None or (self._ghost.pos() - target_pos).manhattanLength() <= 2:
            self._finish_drag_commit(commit=True)
            return

        anim = QPropertyAnimation(self._ghost, b"pos", self)
        anim.setDuration(DRAG_SETTLE_DURATION_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(self._ghost.pos())
        anim.setEndValue(target_pos)
        anim.finished.connect(lambda: self._finish_drag_commit(commit=True))
        self._settle_anim = anim
        anim.start()

    def cancel_drag(self) -> None:
        if self._drag_row is None:
            return
        self._scroll_timer.stop()
        if self._settle_anim is not None:
            self._settle_anim.stop()
            self._settle_anim.deleteLater()
            self._settle_anim = None
        self._drag_target_idx = self._drag_origin_idx
        self._finish_drag_commit(commit=False)

    def _finish_drag_commit(self, commit: bool) -> None:
        drag_row = self._drag_row
        visible = list(self._drag_visible)
        target_idx = self._drag_target_idx
        origin_idx = self._drag_origin_idx

        for anim in self._row_anims.values():
            anim.stop()
            anim.deleteLater()
        self._row_anims.clear()

        if self._settle_anim is not None:
            self._settle_anim.deleteLater()
            self._settle_anim = None

        if self._ghost is not None:
            self._ghost.hide()
            self._ghost.deleteLater()
            self._ghost = None

        if drag_row is not None:
            drag_row.setGraphicsEffect(None)
            drag_row.setCursor(Qt.CursorShape.PointingHandCursor)

        self._drag_row = None
        self._drag_visible = []
        self._drag_origin_idx = -1
        self._drag_target_idx = -1
        self._slot_ys = []
        self._settling = False

        if commit and drag_row is not None and target_idx != origin_idx:
            self._section.reorder_row_to_visible_slot(drag_row, visible, target_idx)

        if self.layout() is not None:
            self.layout().activate()
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._drag_row is not None and 0 <= self._drag_target_idx < len(self._slot_ys):
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            slot_rect = QRectF(
                self._slot_x + 1.0,
                self._slot_ys[self._drag_target_idx] + 2.0,
                max(20.0, self._slot_w - 2.0),
                ROW_HEIGHT - 4.0,
            )
            fill = QColor(theme.color("accent"))
            fill.setAlpha(24)
            border = QColor(theme.color("accent"))
            border.setAlpha(120)
            pen = QPen(border, 1.5, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawRoundedRect(slot_rect, 10.0, 10.0)
            painter.end()


class TaskSection(Card):
    """A collapsible card listing task rows; the rows scroll inside it and support smooth drag reordering."""

    toggled = Signal(bool)
    reordered = Signal(list)

    def __init__(self, title: str, icon_name, parent=None, *, kind: str = KIND_ONETIME):
        super().__init__(parent)
        self.kind = kind
        self.rows = []
        self.shown = 0
        self._expanded = True
        self._collapsible = True
        self._icon_name = icon_name
        self.header = QPushButton(self)
        self.header.setObjectName("sectionHeader")
        self.header.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header.setFixedHeight(46)
        self.header.clicked.connect(self._on_header_clicked)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(20, 20)
        self.title_label = Label(title, "strong")
        self.count_label = Label("", "chip")
        self.chevron = QLabel()
        self.chevron.setFixedSize(14, 14)
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(14, 0, 14, 0)
        header_layout.setSpacing(10)
        for widget in (self.icon_label, self.title_label, self.count_label):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            header_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        header_layout.addStretch(1)
        self.chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        header_layout.addWidget(self.chevron)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rows_container = _TaskListContainer(self)
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(6, 6, 6, 6)
        self.rows_layout.setSpacing(2)
        self.rows_layout.addStretch(1)
        self.scroll.setWidget(self.rows_container)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        layout.addWidget(self.scroll, 1)
        theme.changed.connect(self._refresh_icons)
        self._refresh_icons()

    def set_rows(self, rows) -> None:
        self.rows_container.cancel_drag()
        for row in self.rows:
            self.rows_layout.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.rows = list(rows)
        for row in self.rows:
            self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
        self.shown = len(self.rows)
        self.count_label.setText(str(len(self.rows)))

    def apply_row_order(self, new_rows) -> None:
        if new_rows == self.rows:
            return
        self.rows = list(new_rows)
        for row in self.rows:
            self.rows_layout.removeWidget(row)
        for row in self.rows:
            self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
        self.reordered.emit(list(self.rows))

    def reorder_row(self, dragged_row: TaskRow, visible_rows, insert_visible_idx: int) -> None:
        new_rows = compute_reordered_list(self.rows, dragged_row, visible_rows, insert_visible_idx)
        self.apply_row_order(new_rows)

    def reorder_row_to_visible_slot(self, dragged_row: TaskRow, visible_rows, target_visible_idx: int) -> None:
        new_rows = move_to_visible_slot(self.rows, dragged_row, visible_rows, target_visible_idx)
        self.apply_row_order(new_rows)

    def move_row_action(self, row: TaskRow, action: str) -> None:
        visible = [r for r in self.rows if not r.isHidden()]
        if row not in visible:
            return
        idx = visible.index(row)
        if action == "top":
            self.reorder_row_to_visible_slot(row, visible, 0)
        elif action == "up" and idx > 0:
            self.reorder_row_to_visible_slot(row, visible, idx - 1)
        elif action == "down" and idx < len(visible) - 1:
            self.reorder_row_to_visible_slot(row, visible, idx + 1)

    def set_count_text(self, text: str) -> None:
        if self.count_label.text() != text:
            self.count_label.setText(text)

    def set_title(self, title: str, icon_name) -> None:
        if self.title_label.text() == title and self._icon_name == icon_name:
            return
        self.title_label.setText(title)
        self._icon_name = icon_name
        self._refresh_icons()

    def is_expanded(self) -> bool:
        return self._expanded or not self._collapsible

    def set_expanded(self, expanded: bool) -> None:
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self._update_expansion()
        self.toggled.emit(expanded)

    def set_collapsible(self, collapsible: bool) -> None:
        """A section that cannot collapse stays open and hides its chevron;
        its own collapsed state returns when it becomes collapsible again."""

        if self._collapsible == collapsible:
            return
        self._collapsible = collapsible
        self.header.setCursor(Qt.CursorShape.PointingHandCursor if collapsible else Qt.CursorShape.ArrowCursor)
        self.chevron.setVisible(collapsible)
        self._update_expansion()

    def _update_expansion(self) -> None:
        expanded = self.is_expanded()
        self.scroll.setVisible(expanded)
        set_style_property(self.header, "collapsed", not expanded)
        self._refresh_icons()

    def _on_header_clicked(self) -> None:
        if self._collapsible:
            self.set_expanded(not self._expanded)

    def content_height(self) -> int:
        count = self.shown
        margins = self.rows_layout.contentsMargins()
        return count * ROW_HEIGHT + margins.top() + margins.bottom() + self.rows_layout.spacing() * max(0, count - 1)

    def _refresh_icons(self) -> None:
        dpr = self.devicePixelRatioF()
        source = nav_icon(self._icon_name, trim_transparent=True)
        icon = kit_icon(source, "text", 1.8) if isinstance(source, str) else source
        self.icon_label.setPixmap(icon.pixmap(QSize(20, 20), dpr))
        chevron = "chevron-up" if self.is_expanded() else "chevron-down"
        self.chevron.setPixmap(kit_icon(chevron, "text_tertiary", 2).pixmap(QSize(14, 14), dpr))


# --- detail -----------------------------------------------------------------------

class TaskDetail(QWidget):
    """The selected task: header, status, actions, settings and live info."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.task = None
        self.is_trigger = False
        self.form = None
        self._was_running = False

        self.card = Card()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.card)

        self.title_label = Label("", "title")
        self.title_label.setWordWrap(True)
        self.description_label = Label("", "secondary", word_wrap=True)
        self.status_label = Label("", "caption")
        self.status_label.hide()
        text = QVBoxLayout()
        text.setSpacing(6)
        text.addWidget(self.title_label)
        text.addWidget(self.description_label)
        text.addWidget(self.status_label)

        self.instructions_button = Button(_t("TaskCard", "Instructions"), "info")
        self.instructions_button.clicked.connect(self.show_instructions)
        self.edit_button = Button(_t("TaskCard", "Edit"), "pen")
        self.edit_button.clicked.connect(self.edit_task)
        self.reset_button = Button(_t("ConfigCard", "Reset Config"), "reset", "subtle", "small")
        self.reset_button.clicked.connect(self.reset_config)
        self.more_button = Button(icon="chevron-down")
        self.more_button.setToolTip(_t("TasksPage", "More actions"))
        self.more_menu = QMenu(self.more_button)
        self.more_menu.addAction(_t("ConfigCard", "Add Start Menu Shortcut"), self._create_shortcut)
        self.more_button.clicked.connect(lambda: self.more_menu.exec(
            self.more_button.mapToGlobal(self.more_button.rect().bottomLeft())))
        self.pause_button = Button(_t("TaskCard", "Pause"), "pause")
        self.pause_button.clicked.connect(lambda: self.task and self.task.pause())
        self.stop_button = Button(_t("TaskCard", "Stop"), "stop", "danger")
        self.stop_button.clicked.connect(lambda: self.task and stop_task(self.task))
        self.run_button = Button(_t("TasksPage", "Run task"), "play", "primary")
        self.run_button.clicked.connect(lambda: self.task and start_task(self.task, self))
        self.trigger_label = Label(_t("TaskCard", "Enabled"), "secondary")
        self.trigger_switch = Switch()
        self.trigger_switch.toggled.connect(lambda on: self.task and set_trigger_enabled(self.task, on))

        actions = QHBoxLayout()
        actions.setSpacing(8)
        for widget in (self.instructions_button, self.edit_button, self.more_button,
                       self.pause_button, self.stop_button, self.run_button, self.trigger_label,
                       self.trigger_switch):
            actions.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

        header = QHBoxLayout()
        header.setSpacing(16)
        header.addLayout(text, 1)
        header.addLayout(actions)

        self.tabs = TabStrip("underline")
        self.tabs.add_tab("settings", _t("TasksPage", "Settings"), icon="gear")
        self.tabs.add_tab("info", _t("TaskTab", "Info"), icon="file")
        self.tabs.current_changed.connect(self._show_tab)
        # Reset belongs to the settings it resets, so it sits on the tab row.
        self.tabs.layout().addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.form_scroll = QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.info_table = Table(0, 2)
        self.info_table.setHorizontalHeaderLabels([_t("TaskTab", "Info"), _t("TaskTab", "Value")])
        self.info_table.verticalHeader().hide()
        self.info_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.info_table.horizontalHeader().setStretchLastSection(True)
        # Left-aligned headers line up with the padded cell text below them.
        self.info_table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.info_table.verticalHeader().setDefaultSectionSize(40)
        self.info_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.info_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.pages = AnimatedStackedWidget(Qt.Orientation.Horizontal)
        self.pages.addWidget(self.form_scroll)
        self.pages.addWidget(self.info_table)

        self.placeholder = Label(_t("TasksPage", "Select a task to see its settings."), "secondary")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        layout.addLayout(header)
        layout.addWidget(self.tabs)
        layout.addWidget(self.pages, 1)
        layout.addWidget(self.placeholder, 1)
        self._set_has_task(False)

    def _set_has_task(self, has_task: bool) -> None:
        for widget in (self.title_label, self.description_label, self.tabs, self.pages):
            widget.setVisible(has_task)
        self.placeholder.setVisible(not has_task)
        if not has_task:
            for widget in (self.instructions_button, self.edit_button, self.reset_button, self.more_button,
                           self.pause_button, self.stop_button, self.run_button, self.trigger_label,
                           self.trigger_switch, self.status_label):
                widget.hide()

    def show_task(self, task, is_trigger: bool) -> None:
        self.task = task
        self.is_trigger = is_trigger
        self._set_has_task(task is not None)
        if task is None:
            return
        self.title_label.setText(display_name(task))
        description = _app_tr(getattr(task, 'description', '') or '')
        self.description_label.setText(description)
        self.description_label.setVisible(bool(description))
        old_form, self.form = self.form, None
        if old_form is not None:
            try:
                old_form.setParent(None)
                old_form.deleteLater()
            except RuntimeError:
                pass
        self.form = ConfigForm(task, task.config, task.default_config, task.config_description, task.config_type)
        self.form_scroll.setWidget(self.form)
        self.instructions_button.setVisible(bool(getattr(task, 'instructions', None)))
        self.edit_button.setVisible(bool(getattr(task, 'is_custom', False)))
        self.more_button.setVisible(bool(getattr(task, 'show_create_shortcut', False)))
        # A running task opens on its live info; otherwise on its settings.
        self._was_running = self._is_running(task)
        self._open_tab("info" if self._was_running else "settings")
        self.refresh()

    def _is_running(self, task) -> bool:
        return bool(task is not None and not self.is_trigger and task.enabled and task.running)

    def _open_tab(self, key: str) -> None:
        self.tabs.item("info").setVisible(key == "info" or self._has_info())
        self.tabs.set_current(key)
        self._show_tab(key)

    def _has_info(self) -> bool:
        return self.task is not None and (bool(self.task.info) or self._is_running(self.task))

    def refresh(self) -> None:
        task = self.task
        if task is None:
            return
        running = self._is_running(task)
        if running and not self._was_running:
            # The selected task just started: follow it on the Info tab.
            self._open_tab("info")
        elif (not running) and self._was_running and not bool(task.paused):
            # Task just stopped: return to Settings so the user can edit parameters immediately.
            self._open_tab("settings")
        self._was_running = running
        has_info = self._has_info()
        self.tabs.item("info").setVisible(has_info)
        if not has_info and self.tabs.current_key() == "info":
            self._open_tab("settings")
        self.reset_button.setVisible(self.tabs.current_key() == "settings" and bool(task.default_config)
                                     and self.form is not None and not self.form.is_empty)
        if self.pages.currentWidget() is self.info_table:
            self._fill_info()

        if self.is_trigger:
            for widget in (self.pause_button, self.stop_button, self.run_button):
                widget.hide()
            self.trigger_label.show()
            self.trigger_switch.show()
            if self.trigger_switch.isChecked() != bool(task.enabled):
                self.trigger_switch.blockSignals(True)
                self.trigger_switch.setChecked(bool(task.enabled))
                self.trigger_switch.blockSignals(False)
            self.status_label.hide()
            return

        self.trigger_label.hide()
        self.trigger_switch.hide()
        running = task.enabled and task.running and not task.paused
        pending = start_pending(task)
        self.pause_button.setVisible(running)
        self.stop_button.setVisible(bool(task.enabled) or pending)
        self.run_button.setVisible((not task.enabled or task.paused) and not pending)
        self.run_button.setText(_t("TaskCard", "Resume") if task.enabled and task.paused
                                else _t("TasksPage", "Run task"))
        status = task_status(task, og.executor)
        if status is None:
            self.status_label.hide()
            return
        text, tone, tooltip = status
        if running and getattr(task, 'start_time', 0):
            text = f"{text} · {_t('TaskTab', 'Time Elapsed')} {format_elapsed(time.time() - task.start_time)}"
        elif tooltip:
            text = f"{text} · {tooltip}"
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {theme.color(tone).name()};")
        self.status_label.show()

    def _show_tab(self, key: str) -> None:
        if key == "info":
            self.pages.setCurrentWidget(self.info_table)
            self._fill_info()
        else:
            self.pages.setCurrentWidget(self.form_scroll)
        if self.task is not None:
            self.reset_button.setVisible(key == "settings" and bool(self.task.default_config)
                                         and self.form is not None and not self.form.is_empty)

    def _fill_info(self) -> None:
        info = self.task.info if self.task is not None else {}
        self.info_table.setRowCount(len(info))
        for row, (key, value) in enumerate(info.items()):
            for column, text in enumerate((_app_tr(key), _app_tr(value_to_string(value)))):
                item = self.info_table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    self.info_table.setItem(row, column, item)
                item.setText(text)
                item.setToolTip(text)

    def reset_config(self) -> None:
        if self.task is None:
            return
        self.task.config.reset_to_default()
        if self.form is not None:
            try:
                self.form.update_config()
            except RuntimeError:
                self.show_task(self.task, self.is_trigger)

    def _create_shortcut(self) -> None:
        if self.task is not None:
            self.task.create_shortcut()

    def edit_task(self) -> None:
        if self.task is None:
            return
        og.main_window.edit_task_tab.load_task(self.task)
        og.main_window.switch_to(og.main_window.edit_task_tab)

    def show_instructions(self) -> None:
        instructions = getattr(self.task, 'instructions', None) if self.task is not None else None
        if not instructions:
            return
        import re
        # Auto-link plain URLs while preserving existing <a> tags.
        parts = re.split(r'(<a\s[^>]*>.*?</a>)', instructions, flags=re.DOTALL)
        for i, part in enumerate(parts):
            if not part.startswith('<a '):
                parts[i] = re.sub(r'(https?://[^\s<>"]+)', r'<a href="\1">\1</a>', part)
        dialog = Dialog(self, _app_tr(self.task.name), width=560)
        dialog.set_cancel_visible(False)
        label = dialog.message_label
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setOpenExternalLinks(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        label.setText(''.join(parts).replace('\n', '<br>'))
        label.show()
        dialog.exec()
        dialog.deleteLater()


# --- page -------------------------------------------------------------------------

class TasksPage(QWidget):
    """All visible tasks with filter tabs, a sectioned list and a detail pane.

    Subclasses show another task set by overriding :meth:`collect_tasks`.
    """

    state_name = "tasks_page"
    """Config file remembering the last selected filter tab."""

    def __init__(self, parent=None, title: str = None):
        super().__init__(parent)
        self.setObjectName("TasksPage")
        self.onetime_tasks = []
        self.trigger_tasks = []
        self.rows = {}
        self.groups = {}
        self.selected_task = None

        self.state = Config(self.state_name, {
            "filter": KIND_ALL,
            "onetime_order": [],
            "trigger_order": [],
            "hidden_tasks": [],
        })
        self.title_label = Label(title or _t("MainWindow", "Tasks"), "display")
        self.filter_tabs = TabStrip()
        self.filter_tabs.current_changed.connect(self._on_filter_changed)
        self.hidden_button = Button("", "layers", "subtle", "small")
        self.hidden_button.setToolTip("查看并恢复已隐藏的功能模块")
        self.hidden_button.clicked.connect(self._show_hidden_menu)
        self.hidden_button.hide()
        top = QHBoxLayout()
        top.setSpacing(16)
        top.addWidget(self.title_label)
        top.addWidget(self.filter_tabs)
        top.addStretch(1)
        top.addWidget(self.hidden_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.onetime_section = TaskSection(
            _t("TasksPage", "On-demand"), task_category_icon(KIND_ONETIME, "bolt"), kind=KIND_ONETIME)
        self.trigger_section = TaskSection(
            _t("TasksPage", "Triggers"), task_category_icon(KIND_TRIGGER, "timer"), kind=KIND_TRIGGER)
        self.onetime_section.toggled.connect(lambda _on: self._layout_sections())
        self.trigger_section.toggled.connect(lambda _on: self._layout_sections())
        self.onetime_section.reordered.connect(lambda rows: self._on_section_reordered(KIND_ONETIME, rows))
        self.trigger_section.reordered.connect(lambda rows: self._on_section_reordered(KIND_TRIGGER, rows))
        self.list_column = QVBoxLayout()
        self.list_column.setSpacing(12)
        self.list_column.addWidget(self.onetime_section, 1)
        self.list_column.addWidget(self.trigger_section, 0)
        # Takes the free height when no section does, keeping collapsed headers on top.
        self.list_column.addStretch(0)
        self.list_holder = list_holder = QWidget()
        list_holder.setFixedWidth(LIST_WIDTH)
        list_holder.setLayout(self.list_column)
        self.list_column.setContentsMargins(0, 0, 0, 0)

        self.detail = TaskDetail()
        body = QHBoxLayout()
        body.setSpacing(16)
        body.addWidget(list_holder)
        body.addWidget(self.detail, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(16)
        layout.addLayout(top)
        layout.addLayout(body, 1)
        theme.install(self)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        communicate.task.connect(self._on_task_event)
        communicate.task_list_updated.connect(self.refresh_tasks)
        self.refresh_tasks()

    # --- building -------------------------------------------------------------

    def has_tasks(self) -> bool:
        return bool(self.onetime_tasks or self.trigger_tasks)

    def has_task(self, task) -> bool:
        return task in self.rows

    def collect_tasks(self):
        """``(onetime, triggers)`` this page lists."""
        return visible_tasks(og.executor, getattr(og, 'task_manager', None))

    def refresh_tasks(self) -> None:
        raw_onetime, raw_triggers = self.collect_tasks()
        self.onetime_tasks = apply_saved_order(raw_onetime, self.state.get("onetime_order") or [])
        self.trigger_tasks = apply_saved_order(raw_triggers, self.state.get("trigger_order") or [])
        self.rows = {}
        onetime_rows = [self._make_row(task, False) for task in self.onetime_tasks]
        trigger_rows = [self._make_row(task, True) for task in self.trigger_tasks]
        self.onetime_section.set_rows(onetime_rows)
        self.trigger_section.set_rows(trigger_rows)
        self._build_filters()
        selected = self.selected_task if self.selected_task in self.rows else None
        if selected is None and (self.onetime_tasks or self.trigger_tasks):
            selected = (self.onetime_tasks or self.trigger_tasks)[0]
        self.select_task(selected)
        self._apply_filter()

    def _make_row(self, task, is_trigger: bool) -> TaskRow:
        row = TaskRow(task, is_trigger)
        row.picked.connect(self.select_task)
        row.move_requested.connect(self._on_row_move_requested)
        row.context_menu_requested.connect(self._show_row_context_menu)
        self.rows[task] = row
        return row

    def _hidden_key_set(self) -> set:
        raw = self.state.get("hidden_tasks") or []
        return set(raw)

    def _hidden_task_objects(self):
        hidden = self._hidden_key_set()
        if not hidden:
            return []
        return [t for t in (self.onetime_tasks + self.trigger_tasks) if task_order_key(t) in hidden]

    def hide_task(self, task) -> None:
        key = task_order_key(task)
        current = list(self.state.get("hidden_tasks") or [])
        if key not in current:
            current.append(key)
            self.state["hidden_tasks"] = current
        self._build_filters()
        self._apply_filter()

    def unhide_task(self, task) -> None:
        key = task_order_key(task)
        current = [k for k in (self.state.get("hidden_tasks") or []) if k != key]
        self.state["hidden_tasks"] = current
        self._build_filters()
        self._apply_filter()
        if task in self.rows and not self.rows[task].isHidden():
            self.select_task(task)

    def unhide_all_tasks(self) -> None:
        if self.state.get("hidden_tasks"):
            self.state["hidden_tasks"] = []
        self._build_filters()
        self._apply_filter()

    def _update_hidden_button(self) -> None:
        hidden_objs = self._hidden_task_objects()
        count = len(hidden_objs)
        self.hidden_button.setVisible(count > 0)
        if count > 0:
            self.hidden_button.setText(f"已隐藏 ({count})")

    def _populate_hidden_menu(self, menu: QMenu) -> None:
        hidden_objs = self._hidden_task_objects()
        for task in hidden_objs:
            act = menu.addAction(f"恢复：{display_name(task)}")
            act.triggered.connect(lambda _checked=False, t=task: self.unhide_task(t))
        if hidden_objs:
            menu.addSeparator()
            act_all = menu.addAction("全部恢复显示")
            act_all.triggered.connect(self.unhide_all_tasks)

    def _show_hidden_menu(self) -> None:
        if not self._hidden_task_objects():
            return
        menu = QMenu(self.hidden_button)
        self._populate_hidden_menu(menu)
        menu.exec(self.hidden_button.mapToGlobal(self.hidden_button.rect().bottomLeft()))

    def _show_row_context_menu(self, row: TaskRow, global_pos: QPoint) -> None:
        menu = QMenu(self)
        act_top = menu.addAction("置顶")
        act_up = menu.addAction("上移")
        act_down = menu.addAction("下移")
        menu.addSeparator()
        act_hide = menu.addAction("隐藏该功能")
        hidden_objs = self._hidden_task_objects()
        if hidden_objs:
            sub = menu.addMenu(f"恢复已隐藏功能 ({len(hidden_objs)})")
            self._populate_hidden_menu(sub)
        menu.addSeparator()
        act_reset = menu.addAction("恢复默认排序")
        chosen = menu.exec(global_pos)
        if chosen is act_top:
            self._on_row_move_requested(row, "top")
        elif chosen is act_up:
            self._on_row_move_requested(row, "up")
        elif chosen is act_down:
            self._on_row_move_requested(row, "down")
        elif chosen is act_hide:
            self.hide_task(row.task)
        elif chosen is act_reset:
            self._on_row_move_requested(row, "reset")

    def _on_section_reordered(self, kind: str, rows) -> None:
        tasks = [row.task for row in rows]
        keys = [task_order_key(task) for task in tasks]
        if kind == KIND_TRIGGER:
            self.trigger_tasks = tasks
            self.state["trigger_order"] = keys
        else:
            self.onetime_tasks = tasks
            self.state["onetime_order"] = keys

    def _on_row_move_requested(self, row: TaskRow, action: str) -> None:
        section = self.trigger_section if row.is_trigger else self.onetime_section
        if action == "reset":
            state_key = "trigger_order" if row.is_trigger else "onetime_order"
            self.state[state_key] = []
            self.refresh_tasks()
            return
        if action == "hide":
            self.hide_task(row.task)
            return
        section.move_row_action(row, action)

    def _build_filters(self) -> None:
        current = self.filter_tabs.current_key() or self.state.get("filter") or KIND_ALL
        self.filter_tabs.blockSignals(True)
        self.filter_tabs.clear()

        hidden = self._hidden_key_set()
        vis_onetime = [t for t in self.onetime_tasks if task_order_key(t) not in hidden]
        vis_triggers = [t for t in self.trigger_tasks if task_order_key(t) not in hidden]
        both_kinds = bool(vis_onetime) and bool(vis_triggers)
        groups = task_groups(vis_onetime + vis_triggers)
        self.groups = groups
        self.filter_tabs.add_tab(KIND_ALL, _t("TasksPage", "All"), len(vis_onetime) + len(vis_triggers),
                                 task_category_icon(KIND_ALL))
        if both_kinds:
            self.filter_tabs.add_tab(KIND_ONETIME, _t("TasksPage", "On-demand"), len(vis_onetime),
                                     task_category_icon(KIND_ONETIME, "bolt"))
            self.filter_tabs.add_tab(KIND_TRIGGER, _t("TasksPage", "Triggers"), len(vis_triggers),
                                     task_category_icon(KIND_TRIGGER, "timer"))
        if groups:
            self.filter_tabs.add_separator()
            for name, group_icon in groups.items():
                count = len([t for t in vis_onetime + vis_triggers
                             if getattr(t, 'group_name', None) == name])
                resolved = task_category_icon(GROUP_PREFIX + name, group_icon)
                self.filter_tabs.add_tab(GROUP_PREFIX + name, _app_tr(name), count, resolved)
        self.filter_tabs.setVisible(both_kinds or bool(groups))
        keys = self.filter_tabs.keys()
        self.filter_tabs.set_current(current if current in keys else KIND_ALL)
        self.filter_tabs.blockSignals(False)
        self._update_hidden_button()

    # --- filtering and layout -------------------------------------------------

    def current_filter(self) -> str:
        return self.filter_tabs.current_key() or KIND_ALL

    def set_filter(self, key: str) -> None:
        if key in self.filter_tabs.keys():
            self.filter_tabs.set_current(key)

    def _on_filter_changed(self, key: str) -> None:
        self.state["filter"] = key
        self._apply_filter()

    def _apply_filter(self) -> None:
        # Only the list column changes here; freeze its painting until the new layout settles.
        holder = self.list_holder
        updates_enabled = holder.updatesEnabled()
        holder.setUpdatesEnabled(False)
        sections = (self.onetime_section, self.trigger_section)
        hidden = self._hidden_key_set()
        try:
            key = self.current_filter()
            for section in sections:
                shown = 0
                for row in section.rows:
                    visible = (task_order_key(row.task) not in hidden) and matches_filter(row.task, key, row.is_trigger)
                    row.setVisible(visible)
                    shown += visible
                section.shown = shown
                section.set_count_text(str(shown))
                # Sections collapse only in the All view; a single category is one list.
                section.set_collapsible(key == KIND_ALL)

            for section in sections:
                if not section.shown:
                    section.hide()
            self._layout_sections()
            self._title_sections(key)
            for section in sections:
                if section.shown:
                    section.show()

            if self.selected_task is None or (self.selected_task in self.rows and self.rows[self.selected_task].isHidden()):
                first = next((row for section in sections for row in section.rows if not row.isHidden()), None)
                if first is not None:
                    section = self.trigger_section if first.is_trigger else self.onetime_section
                    section.scroll.verticalScrollBar().setValue(0)
                self.select_task(first.task if first is not None else None, scroll_to=False)

            self.list_column.activate()
            for section in sections:
                if section.shown:
                    self._settle_scrollbars(section.scroll)
            self._update_hidden_button()
        finally:
            holder.setUpdatesEnabled(updates_enabled)

    @staticmethod
    def _settle_scrollbars(scroll) -> None:
        """Update the scroll range and lay out the scrollbars now, not on Qt's
        queued pass, so a reused list never paints with the previous filter's bar."""

        QCoreApplication.sendEvent(scroll, QEvent(QEvent.Type.LayoutRequest))
        # Re-applying the policy lays out the scrollbars synchronously from the new range.
        scroll.setVerticalScrollBarPolicy(scroll.verticalScrollBarPolicy())

    def _title_sections(self, key: str) -> None:
        """A category shown as one section takes the category's name and icon."""

        onetime, trigger = self.onetime_section, self.trigger_section
        single_group = key.startswith(GROUP_PREFIX) and bool(onetime.shown) != bool(trigger.shown)
        for section, kind, title, icon in (
            (onetime, KIND_ONETIME, "On-demand", "bolt"),
            (trigger, KIND_TRIGGER, "Triggers", "timer"),
        ):
            if single_group and section.shown:
                name = key[len(GROUP_PREFIX):]
                section.set_title(_app_tr(name), task_category_icon(key, self.groups.get(name)))
            else:
                section.set_title(_t("TasksPage", title), task_category_icon(kind, icon))

    def _layout_sections(self) -> None:
        # One-time tasks take the free height; triggers keep a short scrolling list
        # unless they are the only section or the one-time section is collapsed.
        onetime, trigger = self.onetime_section, self.trigger_section
        trigger_alone = not onetime.shown or not onetime.is_expanded()

        target_trigger_max = 16777215
        if not trigger.is_expanded():
            target_trigger_max = trigger.header.height() + 2
        elif not trigger_alone:
            target_trigger_max = min(TRIGGER_LIST_MAX_HEIGHT, trigger.content_height()) + trigger.header.height() + 2

        target_onetime_max = 16777215
        if not onetime.is_expanded():
            target_onetime_max = onetime.header.height() + 2

        if trigger.maximumHeight() != target_trigger_max:
            trigger.setMaximumHeight(target_trigger_max)
        if onetime.maximumHeight() != target_onetime_max:
            onetime.setMaximumHeight(target_onetime_max)

        onetime_grows = bool(onetime.shown) and onetime.is_expanded()
        trigger_grows = bool(trigger.shown) and trigger_alone and trigger.is_expanded()
        self.list_column.setStretchFactor(onetime, 1 if onetime_grows else 0)
        self.list_column.setStretchFactor(trigger, 1 if trigger_grows else 0)
        self.list_column.setStretch(2, 0 if onetime_grows or trigger_grows else 1)

    # --- selection and updates ------------------------------------------------

    def select_task(self, task, scroll_to: bool = True) -> None:
        if self.selected_task != task and self.selected_task in self.rows:
            self.rows[self.selected_task].set_selected(False)
        self.selected_task = task
        row = self.rows.get(task)
        if row is not None:
            row.set_selected(True)
            section = self.trigger_section if row.is_trigger else self.onetime_section
            if scroll_to:
                # After a filter change the section still has its old height; scroll
                # once the layout has settled, or the list jumps and springs back.
                def ensure_selected_visible():
                    if self.selected_task == task and self.rows.get(task) is row and not row.isHidden():
                        section.scroll.ensureWidgetVisible(row)

                QTimer.singleShot(0, row, ensure_selected_visible)
        self.detail.show_task(task, row.is_trigger if row is not None else False)

    def _on_task_event(self, task=None) -> None:
        if task is not None and task in self.rows:
            self.rows[task].refresh()
        else:
            for row in self.rows.values():
                row.refresh()
        self.detail.refresh()

    def dispose(self) -> None:
        """Unsubscribe from app events before the page is deleted."""

        self.onetime_section.rows_container.cancel_drag()
        self.trigger_section.rows_container.cancel_drag()
        communicate.task.disconnect(self._on_task_event)
        communicate.task_list_updated.disconnect(self.refresh_tasks)
        self.timer.stop()

    def _tick(self) -> None:
        if not self.isVisible():
            return
        for row in self.rows.values():
            row.refresh()
        self.detail.refresh()
