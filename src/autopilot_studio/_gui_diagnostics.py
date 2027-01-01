"""Debugger and profile views for the selected run."""

from collections.abc import Callable
from functools import partial

from PySide6.QtWidgets import (
    QGridLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ._gui_runtime import RunPanel
from .ipc import JsonObject


class DiagnosticViews:
    def __init__(self, runtime: RunPanel, text: Callable[[str], str]) -> None:
        self.runtime, self.text = runtime, text
        self.debugger, self.profiler = QWidget(), QWidget()
        self.stack, self.timings = QTreeWidget(), QTreeWidget()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.actions = {
            name: QPushButton()
            for name in ("debug_start", "profile_start", "continue", "into", "over", "out")
        }
        controls = QGridLayout()
        for i, step in enumerate(("continue", "into", "over", "out")):
            button = self.actions[step]
            button.clicked.connect(partial(self.advance, step))
            controls.addWidget(button, i // 2, i % 2)
        debug_layout = QVBoxLayout(self.debugger)
        debug_layout.addWidget(self.actions["debug_start"])
        debug_layout.addWidget(self.status)
        debug_layout.addLayout(controls)
        debug_layout.addWidget(self.stack)
        profile_layout = QVBoxLayout(self.profiler)
        profile_layout.addWidget(self.actions["profile_start"])
        profile_layout.addWidget(self.timings)
        self.snapshot: JsonObject = {}
        self.translate()
        self.update({})
        runtime.diagnostic_changed.connect(self.update)

    def translate(self) -> None:
        for name, button in self.actions.items():
            button.setText(self.text(name))
        self.stack.setHeaderLabels([self.text("frame_name"), self.text("frame_value")])
        self.stack.setAccessibleName(self.text("debugger"))
        self.timings.setHeaderLabels(
            [self.text(name) for name in ("function", "line", "calls", "self_ms", "total_ms")]
        )
        self.timings.setAccessibleName(self.text("profiler"))
        self._status()

    def _status(self) -> None:
        key = "debugger_body"
        if self.snapshot.get("waiting"):
            key = "debug_paused"
        elif self.snapshot.get("frames"):
            key = "debug_failure"
        elif self.snapshot.get("mode") == "debug":
            key = "debug_running"
        self.status.setText(self.text(key))

    def advance(self, step: str) -> None:
        instance = self.runtime.selected_id()
        if instance and self.snapshot.get("waiting"):
            for name in ("continue", "into", "over", "out"):
                self.actions[name].setEnabled(False)
            self.runtime.submit("resume", {"instance_id": instance, "step": step})

    def update(self, snapshot: object) -> None:
        data: JsonObject = snapshot if isinstance(snapshot, dict) else {}
        for step in ("continue", "into", "over", "out"):
            self.actions[step].setEnabled(bool(data.get("waiting")) and self.runtime.connected)
        if data == self.snapshot:
            return
        self.snapshot = data
        self._status()
        self.stack.clear()
        self.timings.clear()
        frames = data.get("frames")
        if isinstance(frames, list):
            for frame in frames:
                if isinstance(frame, dict):
                    item = QTreeWidgetItem(
                        self.stack, [str(frame.get("function")), str(frame.get("line"))]
                    )
                    variables = frame.get("variables")
                    if isinstance(variables, list):
                        for variable in variables:
                            if isinstance(variable, dict):
                                QTreeWidgetItem(
                                    item, [str(variable.get("name")), str(variable.get("value"))]
                                )
            if (top := self.stack.topLevelItem(0)) is not None:
                top.setExpanded(True)
        functions = data.get("functions")
        if isinstance(functions, list):
            for row in functions:
                if isinstance(row, dict):
                    QTreeWidgetItem(
                        self.timings,
                        [
                            str(row.get(key))
                            for key in ("function", "line", "calls", "self_ms", "total_ms")
                        ],
                    )
