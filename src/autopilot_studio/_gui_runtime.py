"""Qt presentation of the existing dispatcher and its per-instance journals."""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .contracts import ErrorCode, RunError
from .dispatcher import RuntimeClient
from .ipc import JsonObject, JsonValue

_TERMINAL = {"stopped", "failed"}
_STATES = _TERMINAL | {"starting", "running", "pausing", "paused", "stopping"}
_COMMANDS = ("pause", "resume", "stop", "force_stop", "restart")
_USER = Qt.ItemDataRole.UserRole


def _object(value: JsonValue | UUID) -> JsonObject:
    if not isinstance(value, dict):
        raise RunError(ErrorCode.INVALID_REQUEST, "Invalid runtime reply")
    return value


def _rows(value: JsonValue) -> list[JsonObject]:
    if not isinstance(value, list):
        raise RunError(ErrorCode.INVALID_REQUEST, "Invalid runtime list")
    return [_object(row) for row in value]


@dataclass(frozen=True)
class _Poll:
    dispatcher: str
    states: list[JsonObject]
    operations: dict[str, JsonObject]
    selected: str
    info: JsonObject
    journal: list[JsonObject]
    permissions: JsonObject = field(default_factory=dict)


def _poll(namespace: str, selected: str, pending: tuple[str, ...]) -> _Poll:
    with RuntimeClient(namespace=namespace, timeout=1.5, autostart=False) as client:
        snapshot = _object(client.call("snapshot", timeout=2))
        states = _rows(snapshot.get("instances"))
        operations = {}
        for key in pending:
            try:
                status = _object(client.call("get_operation", {"operation_id": key}, timeout=2))
            except RunError as error:
                if error.code != ErrorCode.TARGET_UNAVAILABLE:
                    raise
                status = {"done": True, "error": {"message": str(error)}}
            operations[key] = status
        if any(row.get("instance_id") == selected for row in states):
            args: JsonObject = {"instance_id": selected}
            info = _object(client.call("info", args, timeout=2))
            entries = _rows(_object(client.call("journal", args, timeout=2)).get("entries"))
            permissions = _object(client.call("permissions", args, timeout=2))
        else:
            info, entries, permissions = {}, [], {}
        return _Poll(
            str(snapshot.get("dispatcher_id")),
            states,
            operations,
            selected,
            info,
            entries,
            permissions,
        )


def _command(
    namespace: str, name: str, args: JsonObject, prepare: Callable[[], object] | None
) -> JsonObject | UUID:
    if prepare is not None:
        prepare()
    with RuntimeClient(
        namespace=namespace,
        timeout=4,
        autostart=name in ("start", "start_project"),
        emergency=name == "emergency-stop",
    ) as client:
        return client.call(name, args, timeout=4)


class RunPanel(QWidget):
    delivered = Signal(str, str, object)
    diagnostic_changed = Signal(object)
    failure_changed = Signal(object)
    permissions_changed = Signal(str, object)

    def __init__(self, text: Callable[[str], str], namespace: str) -> None:
        super().__init__()
        self.text = text
        self.namespace = namespace
        self.pool = QThreadPool.globalInstance()
        self.closed = False
        self.polling = False
        self.command_busy = False
        self.emergency_busy = False
        self.launch_ready = False
        self.connected = False
        self.dispatcher = ""
        self.pending: dict[str, tuple[str, str]] = {}
        self.states: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.notice_key = ""
        self._selected_info: JsonObject = {}
        self.delivered.connect(self._receive)
        self.timer = QTimer(self)
        self.timer.setInterval(350)
        self.timer.timeout.connect(self.refresh)

        self.buttons = {
            key: QPushButton()
            for key in (
                "launch",
                "pause",
                "resume",
                "stop",
                "force_stop",
                "restart",
                "refresh",
                "permissions",
                "errors",
                "performance",
                "emergency",
                "allow_launch",
            )
        }
        self.profiles = QComboBox()
        self.profile_label = QLabel()
        self.profile_label.setBuddy(self.profiles)
        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.currentItemChanged.connect(self._selection)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.journal = QPlainTextEdit()
        self.journal.setReadOnly(True)
        self.journal.setMaximumBlockCount(1024)
        self.journal.document().setUndoRedoEnabled(False)
        self.journal_panel = QWidget()
        journal_layout = QVBoxLayout(self.journal_panel)
        journal_layout.addWidget(self.details)
        journal_layout.addWidget(self.journal)
        self.buttons["refresh"].clicked.connect(self.refresh)
        for name in _COMMANDS:
            self.buttons[name].clicked.connect(partial(self.instance_command, name))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        top, controls = QHBoxLayout(), QGridLayout()
        for widget in (self.profile_label, self.profiles, self.buttons["launch"]):
            top.addWidget(widget)
        top.addStretch()
        for index, name in enumerate(
            (
                *_COMMANDS,
                "refresh",
                "permissions",
                "errors",
                "performance",
                "emergency",
                "allow_launch",
            )
        ):
            controls.addWidget(self.buttons[name], index // 3, index % 3)
        controls.setColumnStretch(3, 1)
        layout.addLayout(top)
        layout.addWidget(self.table)
        layout.addLayout(controls)
        layout.addWidget(self.notice)
        self.translate()
        self._controls()

    def translate(self) -> None:
        self.table.setHeaderLabels(
            [self.text("run_name"), self.text("run_state"), self.text("run_id")]
        )
        self.table.setColumnWidth(0, 220)
        self.table.setColumnWidth(1, 150)
        self.table.setAccessibleName(self.text("runs"))
        self.journal.setAccessibleName(self.text("journal"))
        self.profile_label.setText(self.text("profile"))
        self.profiles.setAccessibleName(self.text("profile"))
        for name, button in self.buttons.items():
            button.setText(self.text(name))
        for i in range(self.table.topLevelItemCount()):
            if (item := self.table.topLevelItem(i)) is not None:
                item.setText(1, self.text(f"state_{self.states[item.data(0, _USER)]}"))
        if self.notice_key:
            self.notice.setText(self.text(self.notice_key))
        self._details()

    def _show_notice(self, key: str = "", *, message: str = "") -> None:
        self.notice_key = key
        self.notice.setText(self.text(key) if key else message)

    def selected_id(self) -> str:
        item = self.table.currentItem()
        return str(item.data(0, _USER)) if item is not None else ""

    def select_instance(self, instance: str) -> None:
        for i in range(self.table.topLevelItemCount()):
            item = self.table.topLevelItem(i)
            if item is not None and item.data(0, _USER) == instance:
                self.table.setCurrentItem(item)
                return

    def _selection(self) -> None:
        self.journal.clear()
        self._selected_info = {}
        self.permissions_changed.emit("", {})
        self._details()
        self._controls()
        if self.connected and not self.polling:
            self.refresh()

    def _details(self) -> None:
        info = self._selected_info
        self.diagnostic_changed.emit(info.get("diagnostics", {}))
        self.failure_changed.emit(info if self.connected else {})
        if not info:
            self.details.setText(self.text("no_run_selected"))
            return
        values = [self.text("run_elapsed").format(float(str(info.get("elapsed", 0))))]
        for key in ("pid", "exit_code"):
            if info.get(key) is not None:
                values.append(self.text(f"run_{key}").format(info[key]))
        error = info.get("error")
        if isinstance(error, dict):
            values.append(str(error.get("message", "")))
        self.details.setText("  ·  ".join(values))

    def _controls(self) -> None:
        state = self.states.get(self.selected_id(), "")
        ready = self.connected and not self.command_busy and not self.pending
        self.buttons["launch"].setEnabled(
            self.launch_ready and not self.command_busy and (not self.pending or not self.connected)
        )
        self.buttons["pause"].setEnabled(ready and state == "running")
        self.buttons["resume"].setEnabled(ready and state == "paused")
        active = self.connected and not self.command_busy and bool(state) and state not in _TERMINAL
        self.buttons["stop"].setEnabled(active and state != "stopping")
        self.buttons["force_stop"].setEnabled(active)
        self.buttons["restart"].setEnabled(
            ready and bool(state) and state not in ("starting", "stopping")
        )
        self.buttons["allow_launch"].setEnabled(ready)
        self.buttons["emergency"].setEnabled(self.connected and not self.emergency_busy)

    def set_launch_ready(self, ready: bool) -> None:
        self.launch_ready = ready
        self._controls()

    def _worker(self, operation: str, label: str, task: Callable[[], object]) -> None:
        try:
            result = task()
        except (RunError, OSError, ValueError, TimeoutError) as error:
            result = error
        self.delivered.emit(operation, label, result)

    def refresh(self) -> None:
        if self.closed or self.polling:
            return
        self.polling = True
        self.pool.start(
            partial(
                self._worker,
                "poll",
                "",
                partial(_poll, self.namespace, self.selected_id(), tuple(self.pending)),
            )
        )

    def submit(
        self,
        name: str,
        args: JsonObject,
        label: str = "",
        prepare: Callable[[], object] | None = None,
    ) -> None:
        emergency = name == "emergency-stop"
        if self.closed or (self.emergency_busy if emergency else self.command_busy):
            return
        if emergency:
            self.emergency_busy = True
        else:
            self.command_busy = True
        self._show_notice("command_pending")
        self._controls()
        self.pool.start(
            partial(
                self._worker, name, label, partial(_command, self.namespace, name, args, prepare)
            )
        )

    def instance_command(self, name: str) -> None:
        instance = self.selected_id()
        if not instance:
            return
        args: JsonObject = {"instance_id": instance}
        if name == "force_stop":
            name, args["force"] = "stop", True
        self.submit(name, args, self.names.get(instance, ""))

    def _receive(self, operation: str, label: str, result: object) -> None:
        if self.closed:
            return
        if operation == "poll":
            if isinstance(result, _Poll):
                self._apply_poll(result)
            else:
                if self.connected or self.pending:
                    self._show_notice("runtime_lost")
                elif not self.notice.text():
                    self._show_notice("runtime_idle")
                self.connected = False
                self.permissions_changed.emit("", {})
                self.failure_changed.emit({})
            self.polling = False
        else:
            if operation == "emergency-stop":
                self.emergency_busy = False
            else:
                self.command_busy = False
            if isinstance(result, UUID):
                self.pending[str(result)] = (operation, label)
            elif isinstance(result, RunError):
                self._show_notice(message=str(result))
            elif isinstance(result, BaseException):
                self._show_notice("runtime_error")
            elif (
                operation == "revoke-permissions"
                and isinstance(result, dict)
                and not result.get("revoked")
            ):
                self._show_notice("permissions_inactive")
            else:
                self._show_notice("command_done")
            self.refresh()
        self._controls()
        if self.pending or (
            self.connected and any(state not in _TERMINAL for state in self.states.values())
        ):
            self.timer.start()
        else:
            self.timer.stop()

    def _apply_poll(self, snapshot: _Poll) -> None:
        if self.dispatcher and self.dispatcher != snapshot.dispatcher:
            self.names.clear()
            self._show_notice("runtime_reconnected")
        elif self.dispatcher and not self.connected:
            self._show_notice("runtime_restored")
        self.connected = True
        self.dispatcher = snapshot.dispatcher
        selected = self.selected_id()
        for key, result in snapshot.operations.items():
            if key not in self.pending or not result.get("done"):
                continue
            operation, label = self.pending.pop(key)
            failure = result.get("error")
            if isinstance(failure, dict):
                self._show_notice(message=str(failure.get("message", "")))
            else:
                self._show_notice("command_done")
                if operation in ("start", "start_project", "restart"):
                    selected = str(result.get("instance_id", ""))
                    self.names[selected] = label
        states = {}
        for row in snapshot.states:
            instance, state = row.get("instance_id"), row.get("state")
            if isinstance(instance, str) and isinstance(state, str) and state in _STATES:
                states[instance] = state
        if states != self.states:
            self.states = states
            self.table.blockSignals(True)
            self.table.clear()
            for instance, state in states.items():
                item = QTreeWidgetItem(
                    [
                        self.names.get(instance) or self.text("run_fallback"),
                        self.text(f"state_{state}"),
                        instance[:8],
                    ]
                )
                item.setData(0, _USER, instance)
                item.setToolTip(2, instance)
                self.table.addTopLevelItem(item)
            self.select_instance(selected)
            first = self.table.topLevelItem(0)
            if self.table.currentItem() is None and first is not None:
                self.table.setCurrentItem(first)
            self.table.blockSignals(False)
        elif selected:
            self.select_instance(selected)
        if self.selected_id() == snapshot.selected:
            self._selected_info = snapshot.info
            self.permissions_changed.emit(
                f"{snapshot.dispatcher}/{snapshot.selected}", snapshot.permissions
            )
            script = snapshot.info.get("script")
            current = self.table.currentItem()
            if isinstance(script, str) and current is not None:
                self.names[snapshot.selected] = Path(script).name
                current.setText(0, Path(script).name)
            journal = "\n".join(
                f"{entry.get('at', '')}  [{entry.get('kind', '')}]  {entry.get('text', '')}"
                for entry in snapshot.journal
            )
        else:
            self._selected_info = {}
            self.permissions_changed.emit("", {})
            journal = ""
            if self.selected_id():
                QTimer.singleShot(0, self.refresh)
        if journal != self.journal.toPlainText():
            self.journal.setPlainText(journal)
            scrollbar = self.journal.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
        self._details()

    def shutdown(self) -> None:
        self.closed = True
        self.timer.stop()
