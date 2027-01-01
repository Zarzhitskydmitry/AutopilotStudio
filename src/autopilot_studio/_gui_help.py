"""Offline reference using the same operation catalog as the CLI."""

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .catalog import OperationInfo, operations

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
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.entries)
        splitter.addWidget(self.details)
        splitter.setStretchFactor(1, 2)
        layout = QVBoxLayout(self)
        layout.addWidget(self.search)
        layout.addWidget(splitter)
        self.search.textChanged.connect(self._filter)
        self.entries.currentRowChanged.connect(self._show)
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
        self._filter()

    def _filter(self) -> None:
        query = self.search.text().casefold().split()
        active = self.entries.currentItem()
        previous = active.text() if active is not None else ""
        examples = [(en if self.english() else ru, source) for ru, en, source in _EXAMPLES]
        documents = [*examples, *((item.name, self._format(item)) for item in self.catalog)]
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
