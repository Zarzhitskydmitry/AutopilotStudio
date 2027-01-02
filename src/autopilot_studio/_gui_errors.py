"""Failed runs and explicitly authorized local screenshots."""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from threading import Event

from PySide6.QtCore import QModelIndex, QSignalBlocker, QStandardPaths, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ._gui_diagnostics import show_frames
from ._gui_runtime import RunPanel
from ._gui_tool_commands import save_error_screenshot, screenshot_destination
from .ipc import JsonObject
from .windows import WindowCandidate, WindowError

_ID = Qt.ItemDataRole.UserRole


class ErrorPanel(QWidget):
    notice = Signal(str)
    screenshot_finished = Signal(bool)

    def __init__(
        self,
        runtime: RunPanel,
        candidate: Callable[[], WindowCandidate | None],
        confirm: Callable[[str], bool],
    ) -> None:
        super().__init__()
        self.runtime, self.candidate, self.confirm = runtime, candidate, confirm
        self.text = runtime.text
        self.errors, self.stack = QTreeWidget(), QTreeWidget()
        self.errors.setRootIsDecorated(False)
        self.summary, self.feedback = QLabel(), QLabel()
        for label in (self.summary, self.feedback):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.screenshot, self.journal = QPushButton(), QPushButton()
        self.screenshot.clicked.connect(self._take_screenshot)
        self.screenshot_finished.connect(self._finished)
        self.errors.currentItemChanged.connect(self._select)
        self.runtime.failure_changed.connect(self.update_errors)
        self.dispatcher = ""
        self.seen: set[str] = set()
        self.rows: list[tuple[str, str]] = []
        self.info: JsonObject = {}
        self.busy = False
        self.cancel = Event()
        self.feedback_key = ""
        layout = QVBoxLayout(self)
        layout.addWidget(self.errors)
        layout.addWidget(self.summary)
        layout.addWidget(self.stack)
        buttons = QHBoxLayout()
        buttons.addWidget(self.journal)
        buttons.addWidget(self.screenshot)
        layout.addLayout(buttons)
        layout.addWidget(self.feedback)
        self.translate()

    def translate(self) -> None:
        self.errors.setHeaderLabels([self.text("run_name"), self.text("run_id")])
        self.stack.setHeaderLabels([self.text("frame_name"), self.text("frame_value")])
        self.stack.setAccessibleName(self.text("error_stack"))
        self.screenshot.setText(self.text("error_screenshot"))
        self.journal.setText(self.text("journal"))
        self._feedback(self.feedback_key)
        self._render()

    def select_latest(self) -> None:
        if self.runtime.selected_id() not in dict(self.rows) and self.rows:
            self.runtime.select_instance(self.rows[-1][0])

    def _select(self, current: QTreeWidgetItem | None) -> None:
        if current is not None:
            self.runtime.select_instance(str(current.data(0, _ID)))

    def update_errors(self, payload: object) -> None:
        runtime = self.runtime
        if runtime.dispatcher != self.dispatcher:
            self.seen.clear()
            self.dispatcher = runtime.dispatcher
        rows = (
            [
                (instance, runtime.names.get(instance) or self.text("run_fallback"))
                for instance, state in runtime.states.items()
                if state == "failed"
            ]
            if runtime.connected
            else []
        )
        if runtime.connected:
            failed = {instance for instance, _ in rows}
            new = failed - self.seen
            self.seen = failed
            if new:
                self.notice.emit(self.text("error_notice").format(len(new)))
        selected = runtime.selected_id()
        with QSignalBlocker(self.errors):
            if rows != self.rows:
                self.rows = rows
                self.errors.clear()
                for instance, label in rows:
                    item = QTreeWidgetItem(self.errors, [label, instance[:8]])
                    item.setData(0, _ID, instance)
            for index in range(self.errors.topLevelItemCount()):
                row_item = self.errors.topLevelItem(index)
                if row_item is not None and row_item.data(0, _ID) == selected:
                    self.errors.setCurrentItem(row_item)
                    break
            else:
                self.errors.setCurrentIndex(QModelIndex())
        info = payload if isinstance(payload, dict) and selected in dict(rows) else {}
        if info != self.info:
            self.info = info
            diagnostics = info.get("diagnostics")
            failure = diagnostics.get("failure") if isinstance(diagnostics, dict) else None
            show_frames(self.stack, failure.get("frames") if isinstance(failure, dict) else None)
        self._render()

    def _render(self) -> None:
        error = self.info.get("error")
        self.journal.setEnabled(isinstance(error, dict))
        self.screenshot.setEnabled(
            isinstance(error, dict) and not self.busy and self.candidate() is not None
        )
        if not isinstance(error, dict):
            self.summary.setText(self.text("error_empty"))
            return
        info = self.info.get("diagnostics")
        failure = info.get("failure") if isinstance(info, dict) else None
        source = failure.get("source") if isinstance(failure, dict) else None
        kind = source if source in ("ocr", "window") else "script"
        cleanup = (
            "error_cleaned"
            if self.info.get("cleanup_confirmed") is True
            else "error_cleanup_unknown"
        )
        parts = [
            self.text(f"error_source_{kind}"),
            str(error.get("code", "")),
            str(error.get("message", "")),
        ]
        if isinstance(failure, dict):
            parts.append(str(failure.get("exception", "")))
        if not self.stack.topLevelItemCount():
            parts.append(self.text("error_no_stack"))
        if self.candidate() is None:
            parts.append(self.text("error_choose_window"))
        self.summary.setText(
            " · ".join(dict.fromkeys(part for part in parts if part)) + "\n" + self.text(cleanup)
        )

    def target_changed(self) -> None:
        self._render()

    def _feedback(self, key: str) -> None:
        self.feedback_key = key
        self.feedback.setText(self.text(key) if key else "")

    def _take_screenshot(self) -> None:
        if self.busy or not isinstance(self.info.get("error"), dict):
            return
        candidate = self.candidate()
        if candidate is None:
            return
        identity = self.runtime.dispatcher, self.runtime.selected_id()
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.text("error_screenshot"),
            str(Path(folder) / "autopilot-error.png"),
            "PNG (*.png)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not path:
            return
        try:
            destination = screenshot_destination(Path(path))
        except OSError, ValueError:
            self._feedback("error_bad_destination")
            return
        if (
            not self.confirm(
                self.text("error_consent").format(
                    candidate.title, candidate.process.pid, destination
                )
            )
            or identity != (self.runtime.dispatcher, self.runtime.selected_id())
            or not self.runtime.connected
            or self.candidate() != candidate
            or self.cancel.is_set()
        ):
            return
        self.busy = True
        self._feedback("error_saving")
        self._render()
        QThreadPool.globalInstance().start(partial(self._save, candidate, destination))

    def _save(self, candidate: WindowCandidate, destination: Path) -> None:
        try:
            save_error_screenshot(candidate, destination, self.cancel)
        except WindowError, OSError, ValueError:
            self.screenshot_finished.emit(False)
        else:
            self.screenshot_finished.emit(True)

    def _finished(self, success: bool) -> None:
        if self.cancel.is_set():
            return
        self.busy = False
        self._feedback("error_saved" if success else "error_screenshot_failed")
        self._render()

    def shutdown(self) -> None:
        self.cancel.set()
