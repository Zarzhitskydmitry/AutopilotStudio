"""Plugin manager dialog. Package inspection and sandbox calls run off the UI thread."""

import json
from collections.abc import Callable
from functools import partial

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ._plugin_sources import PluginSource
from .contracts import RunError
from .plugin_manager import InstalledPlugin, PluginManager, PluginPackage
from .plugin_sdk import NATIVE_ABI_VERSION, PLUGIN_API_VERSION, json_object


class _Delivery(QObject):
    completed = Signal(object, object)


class PluginDialog(QDialog):
    changed = Signal()

    def __init__(
        self,
        parent: QWidget,
        manager: PluginManager,
        english: Callable[[], bool],
        confirm: Callable[[str], bool],
    ) -> None:
        super().__init__(parent)
        self.manager, self.english, self.confirm = manager, english, confirm
        self.setWindowTitle(self._label("Плагины", "Plugins"))
        self.resize(690, 540)
        self.entries = QListWidget()
        self.entries.setAccessibleName(self.windowTitle())
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName(self._label("Результат операции", "Operation result"))
        self.output.setMaximumHeight(110)
        self.output.setMaximumBlockCount(200)
        self.operation = QComboBox()
        self.operation.setAccessibleName(self._label("Операция плагина", "Plugin operation"))
        layout = QVBoxLayout(self)
        for widget in (self.entries, self.detail, self.operation):
            layout.addWidget(widget)
        actions = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for key, ru, en, handler in (
            ("install", "Установить…", "Install…", self._choose),
            ("update", "Обновить…", "Update…", partial(self._choose, True)),
            ("enable", "Включить", "Enable", partial(self._enabled, True)),
            ("disable", "Отключить", "Disable", partial(self._enabled, False)),
            ("run", "Выполнить…", "Run…", self._run),
            ("remove", "Удалить", "Remove", self._remove),
        ):
            button = QPushButton(self._label(ru, en))
            button.clicked.connect(handler if key != "install" else partial(self._choose, False))
            actions.addWidget(button)
            self.buttons[key] = button
        layout.addLayout(actions)
        layout.addWidget(self.output)
        self.items: list[InstalledPlugin] = []
        self.busy = False
        self.entries.currentRowChanged.connect(self._selection)
        self._delivery = _Delivery()
        self._delivery.completed.connect(self._finished)
        self.refresh()

    def _label(self, ru: str, en: str) -> str:
        return en if self.english() else ru

    def _selected(self) -> InstalledPlugin | None:
        row = self.entries.currentRow()
        return self.items[row] if 0 <= row < len(self.items) else None

    def refresh(self) -> None:
        previous = self._selected()
        try:
            items = self.manager.installed()
        except (RunError, ValueError) as error:
            self.output.appendPlainText(str(error))
            return
        self.items = [items[key] for key in sorted(items)]
        self.entries.clear()
        self.entries.addItems(
            [f"{item.manifest.id}  {item.manifest.version}" for item in self.items]
        )
        selected = next(
            (
                row
                for row, item in enumerate(self.items)
                if previous is not None and item.manifest.id == previous.manifest.id
            ),
            0,
        )
        self.entries.setCurrentRow(selected)
        self._selection()

    def _describe(self, item: PluginPackage | InstalledPlugin) -> str:
        manifest = item.manifest
        runtime = f"{manifest.runtime} · API {PLUGIN_API_VERSION}"
        if manifest.runtime == "rust":
            runtime += f" · ABI {NATIVE_ABI_VERSION}"
        dependencies = ", ".join(f"{key} {version}" for key, version in manifest.dependencies)
        return "\n".join(
            (
                f"{manifest.id} {manifest.version}",
                runtime,
                self._label("Запрашиваемые разрешения: нет", "Requested permissions: none"),
                self._label("Зависимости: ", "Dependencies: ") + (dependencies or "—"),
                f"SHA-256 {item.digest}",
            )
        )

    def _selection(self) -> None:
        item = self._selected()
        self.detail.clear()
        self.operation.clear()
        if item is not None:
            status = (
                self._label("Включён", "Enabled")
                if item.enabled
                else self._label("Отключён", "Disabled")
            )
            docs = "\n\n".join(f"{key}\n{body}" for key, body in item.manifest.documentation())
            self.detail.setPlainText(f"{status}\n{self._describe(item)}\n\n{docs}")
            self.operation.addItems([op.id for op in item.manifest.operations])
        self.buttons["install"].setEnabled(not self.busy)
        for key in ("update", "remove", "enable", "disable", "run"):
            available = item is not None
            if item is not None and key in ("enable", "disable", "run"):
                available = item.enabled == (key != "enable")
            self.buttons[key].setEnabled(available and not self.busy)

    def _work(self, action: Callable[[], object], done: Callable[[object], None]) -> None:
        self.busy = True
        self._selection()
        self.output.appendPlainText(self._label("Выполняется…", "Working…"))
        delivery = self._delivery

        def worker() -> None:
            try:
                delivery.completed.emit(done, action())
            except (RunError, ValueError, RecursionError) as error:
                delivery.completed.emit(None, str(error))

        QThreadPool.globalInstance().start(worker)

    def _finished(self, done: Callable[[object], None] | None, result: object) -> None:
        self.busy = False
        self._selection()
        self.output.clear()
        if done is None:
            self.output.appendPlainText(str(result))
        else:
            done(result)

    def _choose(self, update: bool = False) -> None:
        previous = self._selected() if update else None
        options = {
            self._label("Папка", "Folder"): "folder",
            self._label("ZIP-архив", "ZIP archive"): "archive",
            "Git": "git",
        }
        saved = self._label("Исходный источник", "Original source")
        if previous is not None:
            options = {saved: previous.source.kind, **options}
        choice, accepted = QInputDialog.getItem(
            self,
            self.windowTitle(),
            self._label("Источник", "Source"),
            list(options),
            editable=False,
        )
        if not accepted:
            return
        kind = options[choice]
        if choice == saved and previous is not None:
            location = previous.source.location
        elif kind == "folder":
            location = QFileDialog.getExistingDirectory(self)
        elif kind == "archive":
            location, _ = QFileDialog.getOpenFileName(self, filter="ZIP (*.zip)")
        else:
            location, accepted = QInputDialog.getText(
                self,
                "Git",
                self._label("Локальный путь или HTTPS URL", "Local path or HTTPS URL"),
            )
            if not accepted:
                return
        if location:
            self.review(PluginSource(kind, location), previous)

    def review(self, source: PluginSource, previous: InstalledPlugin | None = None) -> None:
        network = source.kind == "git" and source.location.lower().startswith("https://")
        if network and not self.confirm(
            self._label(
                "Разрешить обращение к указанному HTTPS-репозиторию Git?",
                "Allow a connection to the selected HTTPS Git repository?",
            )
        ):
            return

        def commit(value: object) -> None:
            assert isinstance(value, PluginPackage)
            if not self.isVisible():
                return
            heading = (
                self._label(
                    "Установить плагин в отключённом состоянии?",
                    "Install this plugin in a disabled state?",
                )
                if previous is None
                else self._label(
                    "Обновить плагин и отключить его до нового подтверждения?",
                    "Update and disable this plugin until approved again?",
                )
            )
            if self.confirm(f"{heading}\n\n{self._describe(value)}"):
                self._work(partial(self.manager.install, value, update=previous), self._changed)

        self._work(partial(self.manager.inspect, source, allow_network=network), commit)

    def _changed(self, result: object) -> None:
        self.refresh()
        self.changed.emit()
        self.output.appendPlainText(self._label("Изменения сохранены.", "Changes saved."))

    def _enabled(self, enabled: bool) -> None:
        item = self._selected()
        if item is None:
            return
        if enabled and not self.confirm(
            self._label("Разрешить выполнение в LPAC?", "Allow execution in LPAC?")
            + "\n\n"
            + self._describe(item)
        ):
            return
        self._work(
            partial(self.manager.set_enabled, item.manifest.id, enabled, digest=item.digest),
            self._changed,
        )

    def _remove(self) -> None:
        item = self._selected()
        if item is not None and self.confirm(
            self._label("Удалить установленный плагин?", "Remove the installed plugin?")
            + f"\n{item.manifest.id} {item.manifest.version}"
        ):
            self._work(partial(self.manager.remove, item), self._changed)

    def _run(self) -> None:
        item = self._selected()
        if item is None:
            return
        text, accepted = QInputDialog.getMultiLineText(
            self,
            self.windowTitle(),
            self._label("Входной объект JSON", "JSON input object"),
            "{}",
        )
        if accepted:
            operation = self.operation.currentText()

            def invoke() -> object:
                return self.manager.invoke(item.manifest.id, operation, json_object(text.encode()))

            self._work(
                invoke,
                lambda result: self.output.appendPlainText(
                    json.dumps(result, ensure_ascii=False, indent=2)
                ),
            )
