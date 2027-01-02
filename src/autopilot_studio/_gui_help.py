"""Offline reference using the same operation catalog as the CLI."""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .catalog import OperationInfo, operations
from .contracts import RunError
from .plugin_sdk import PluginManifest, read_manifest

_EXAMPLES = (
    (
        "Числа и проценты",
        "Numbers and percentages",
        """from autopilot_studio.api import parse_number

percent = parse_number("25%", "ru-RU")
print(percent.value)
""",
    ),
    (
        "Окно и размер кадра",
        "Window and frame dimensions",
        """from autopilot_studio.api import Studio

with Studio() as studio:
    window = studio.select_window("Тестовое окно")
    frame = studio.capture(window=window, client_only=True)
    size = studio.frames.describe(studio.owner, frame)
    print(size.width, size.height)
""",
    ),
)


class HelpPanel(QWidget):
    def __init__(self, english: Callable[[], bool]) -> None:
        super().__init__()
        self.english = english
        self.catalog = operations()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.entries = QListWidget()
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.documents: list[tuple[str, str]] = []
        self.plugin_documents: tuple[tuple[str, str], ...] = ()
        self.installed_documents: tuple[tuple[str, str], ...] = ()
        self.open_plugin = QPushButton()
        self.plugin_status = QLabel()
        self.plugin_status.setTextFormat(Qt.TextFormat.PlainText)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.entries)
        splitter.addWidget(self.details)
        splitter.setStretchFactor(1, 2)
        layout = QVBoxLayout(self)
        layout.addWidget(self.search)
        layout.addWidget(self.open_plugin)
        layout.addWidget(self.plugin_status)
        layout.addWidget(splitter)
        self.search.textChanged.connect(self._filter)
        self.entries.currentRowChanged.connect(self._show)
        self.open_plugin.clicked.connect(self._choose_plugin)
        self.translate()

    def _format(self, item: OperationInfo) -> str:
        en = self.english()
        parameters = []
        for parameter in item.parameters:
            annotation = parameter.annotation or "—"
            default = f" = {parameter.default}" if parameter.default is not None else ""
            parameters.append(f"  {parameter.name}: {annotation}{default}  [{parameter.kind}]")
        return "\n".join(
            (
                item.name + item.signature,
                item.description,
                "",
                "Parameters" if en else "Параметры",
                *(parameters or ["  —"]),
                "",
                f"{'Returns' if en else 'Результат'}  {item.returns or '—'}",
                f"{'Exceptions' if en else 'Исключения'}  {', '.join(item.errors)}",
                f"{'Limits' if en else 'Ограничения'}  {item.limits}",
                "",
                "Example" if en else "Пример",
                item.example,
            )
        )

    def translate(self) -> None:
        en = self.english()
        search = "Search offline reference" if en else "Поиск по офлайн-справке"
        self.search.setPlaceholderText(search)
        self.search.setAccessibleName(search)
        self.entries.setAccessibleName("Reference entries" if en else "Статьи справки")
        self.details.setAccessibleName("Reference details" if en else "Текст справки")
        self.open_plugin.setText("Open plugin reference…" if en else "Открыть справку плагина…")
        self._filter()

    def _filter(self) -> None:
        query = self.search.text().casefold().split()
        active = self.entries.currentItem()
        previous = active.text() if active is not None else ""
        examples = [(en if self.english() else ru, source) for ru, en, source in _EXAMPLES]
        documents = [
            *examples,
            *((item.name, self._format(item)) for item in self.catalog),
            *dict((*self.installed_documents, *self.plugin_documents)).items(),
        ]
        self.documents = [
            (name, body)
            for name, body in documents
            if all(word in f"{name} {body}".casefold() for word in query)
        ]
        self.entries.clear()
        self.entries.addItems([name for name, _ in self.documents])
        if self.documents:
            row = next((i for i, (name, _) in enumerate(self.documents) if name == previous), 0)
            self.entries.setCurrentRow(row)
        else:
            self._show(-1)

    def _show(self, row: int) -> None:
        text = (
            self.documents[row][1]
            if 0 <= row < len(self.documents)
            else ("No matching entries" if self.english() else "Ничего не найдено")
        )
        self.details.setPlainText(text)

    def _choose_plugin(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, self.open_plugin.text(), "", "JSON (*.json)")
        if path:
            self.load_plugin_help(Path(path))

    def set_installed_plugins(self, manifests: list[PluginManifest]) -> None:
        self.installed_documents = tuple(
            item for manifest in manifests for item in manifest.documentation()
        )
        self._filter()

    def load_plugin_help(self, path: Path) -> bool:
        try:
            manifest = read_manifest(path)
        except OSError, ValueError, RecursionError, RunError:
            self.plugin_status.setText(
                "Plugin metadata is unavailable."
                if self.english()
                else "Не удалось прочитать метаданные плагина."
            )
            return False
        self.plugin_status.setText(manifest.id)
        self.plugin_documents = manifest.documentation()
        self.search.setText(manifest.id)
        self._filter()
        return True
