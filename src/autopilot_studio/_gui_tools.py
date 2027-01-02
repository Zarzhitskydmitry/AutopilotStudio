"""Workspace tools for previewing a window and building read-only Python commands."""

import re
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from threading import Event

from PySide6.QtCore import QSignalBlocker, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ._gui_capture import FramePreview
from ._gui_tool_commands import (
    Area,
    Command,
    Preview,
    WindowBenchmark,
    inspect_window,
    list_windows,
    python_source,
)
from .api import CaptureError, CaptureMethod, ErrorCode, WindowError
from .capture import CaptureAttempt
from .windows import WindowCandidate

_OPERATIONS = ("capture", "template", "color", "ocr")
_METHODS = tuple(CaptureMethod)
_TEXT = {
    "window": ("Окно", "Window"),
    "refresh": ("Обновить список", "Refresh windows"),
    "method": ("Метод захвата", "Capture method"),
    "capture": ("Захват", "Capture"),
    "grab": ("Обновить кадр", "Refresh frame"),
    "preview": ("Нет кадра", "No frame"),
    "left": ("X", "X"),
    "top": ("Y", "Y"),
    "width": ("Ширина", "Width"),
    "height": ("Высота", "Height"),
    "whole": ("Весь кадр", "Entire frame"),
    "operation": ("Операция", "Operation"),
    "template": ("Шаблон BMP", "BMP template"),
    "browse": ("Открыть…", "Browse…"),
    "threshold": ("Порог совпадения", "Match threshold"),
    "color": ("Цвет RGB", "RGB color"),
    "tolerance": ("Допуск", "Tolerance"),
    "ocr": ("OCR", "OCR"),
    "engine": ("Движок OCR", "OCR engine"),
    "language": ("Языки OCR", "OCR languages"),
    "digits": ("Только цифры", "Digits only"),
    "test": ("Проверить", "Test"),
    "cancel": ("Отменить", "Cancel"),
    "build": ("Собрать Python", "Build Python"),
    "copy": ("Копировать", "Copy"),
    "insert": ("Вставить в редактор", "Insert into editor"),
    "result": ("Результат", "Result"),
    "match": ("Найдено", "Match"),
    "no_match": ("Ничего не найдено", "No match"),
    "low_confidence": ("Низкая достоверность", "Low confidence"),
    "captured": ("Кадр получен", "Frame captured"),
    "idle": ("Обновите список и выберите окно.", "Refresh the list and choose a window."),
    "busy": ("Выполняется…", "Working…"),
    "choose": ("Выберите окно", "Choose a window"),
    "ready": ("Обновите кадр выбранного окна.", "Refresh the selected window's frame."),
    "region_help": (
        "Выделите область мышью или задайте X, Y, ширину и высоту.",
        "Drag a region or enter X, Y, width and height.",
    ),
    "invalid_color": ("Введите цвет в формате #RRGGBB.", "Enter a color as #RRGGBB."),
    "no_template": ("Выберите файл BMP.", "Choose a BMP file."),
    "invalid_region": ("Область выходит за границы кадра.", "The region extends beyond the frame."),
    "no_editor": ("Откройте редактируемый файл Python.", "Open an editable Python file."),
    "unavailable": (
        "Источник недоступен. Обновите список или кадр.",
        "Source unavailable. Refresh the window list or frame.",
    ),
    "frame_px": ("Кадр", "Frame"),
    "screen_px": ("Экран", "Screen"),
}


class ToolsPanel(QWidget):
    delivered = Signal(str, object)
    target_changed = Signal(str)

    def __init__(self, english: Callable[[], bool], insert: Callable[[str], bool]) -> None:
        super().__init__()
        self.english = english
        self.insert = insert
        self._labels: list[tuple[QLabel, str]] = []
        self._buttons: list[tuple[QPushButton, str]] = []
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.cancel = Event()
        self.busy = False
        self.closed = False
        self.current: Preview | None = None
        self.status_key = "idle"
        self.status_detail = ""
        self.candidates: tuple[WindowCandidate, ...] = ()
        self.windows = QComboBox()
        self.windows.setMinimumContentsLength(12)
        self.windows.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.methods = QComboBox()
        self.methods.addItems([str(method) for method in _METHODS])
        self.operations = QComboBox()
        self.operations.addItems(_OPERATIONS)
        self.refresh = self._button("refresh", self.refresh_windows)
        self.capture_button = self._button("grab", self.capture)
        self.stop = self._button("cancel", self._cancel)
        self.test = self._button("test", self.test_frame)
        self.build = self._button("build", self.build_command)
        self.copy = self._button("copy", self._copy)
        self.insert_button = self._button("insert", self._insert)
        self.whole = self._button("whole", self._reset_region)
        self.preview = FramePreview()
        self.preview.selected.connect(self._region_selected)
        self.coordinates = QLabel()
        self.coordinates.setWordWrap(True)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        self.code = QPlainTextEdit()
        self.code.setReadOnly(True)

        self.region = tuple(QSpinBox() for _ in range(4))
        region_row = QHBoxLayout()
        for field, key in zip(self.region, ("left", "top", "width", "height"), strict=True):
            label = QLabel()
            label.setBuddy(field)
            self._labels.append((label, key))
            region_row.addWidget(label)
            region_row.addWidget(field)
            field.valueChanged.connect(self._update_region)
        region_row.addWidget(self.whole)
        image = QWidget()
        image_layout = QVBoxLayout(image)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_layout.addWidget(self.preview, 1)
        image_layout.addLayout(region_row)
        image_layout.addWidget(self.coordinates)

        self.output = QTabWidget()
        self.output.addTab(self.result, "")
        self.output.addTab(self.code, "Python")
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(image)
        splitter.addWidget(self.output)
        splitter.setStretchFactor(0, 2)

        window_row = QHBoxLayout()
        window_row.addWidget(self.windows, 1)
        window_row.addWidget(self.refresh)
        window_row.addWidget(self.methods)
        window_row.addWidget(self.capture_button)
        window_row.addWidget(self.stop)
        control_row = QHBoxLayout()
        control_row.addWidget(self.operations)
        control_row.addWidget(self._build_options(), 1)
        actions = QHBoxLayout()
        for button in (self.test, self.build, self.copy, self.insert_button):
            actions.addWidget(button)
        actions.addStretch()
        layout = QVBoxLayout(self)
        layout.addLayout(window_row)
        layout.addWidget(splitter, 1)
        layout.addLayout(control_row)
        layout.addLayout(actions)
        layout.addWidget(self.status)

        self.windows.currentIndexChanged.connect(self._reset)
        self.methods.currentIndexChanged.connect(self._reset)
        self.operations.currentIndexChanged.connect(self.options.setCurrentIndex)
        self.operations.currentIndexChanged.connect(self._invalidate)
        self.delivered.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        self.translate()
        self._controls()

    def _build_options(self) -> QStackedWidget:
        self.template = QLineEdit()
        self.threshold = QDoubleSpinBox()
        self.threshold.setRange(0, 1)
        self.threshold.setSingleStep(0.05)
        self.threshold.setValue(1)
        template_row = QHBoxLayout()
        template_row.addWidget(self.template)
        template_row.addWidget(self._button("browse", self._browse))
        self.color = QLineEdit("#FF0000")
        self.color.setMaxLength(7)
        self.tolerance = QSpinBox()
        self.tolerance.setRange(0, 255)
        self.engine = QComboBox()
        self.engine.addItems(["Tesseract", "Windows OCR"])
        self.languages = QLineEdit("eng")
        self.languages.setMaxLength(527)
        self.digits = QCheckBox()
        self.options = QStackedWidget()
        for rows in (
            (),
            (
                ("template", template_row, self.template),
                ("threshold", self.threshold, self.threshold),
            ),
            (("color", self.color, self.color), ("tolerance", self.tolerance, self.tolerance)),
            (("engine", self.engine, self.engine), ("language", self.languages, self.languages)),
        ):
            widget = QWidget()
            form = QFormLayout(widget)
            form.setContentsMargins(8, 0, 0, 0)
            for key, field, buddy in rows:
                label = QLabel()
                label.setBuddy(buddy)
                self._labels.append((label, key))
                form.addRow(label, field)
            if rows and rows[0][0] == "engine":
                form.addRow(self.digits)
            self.options.addWidget(widget)
        for field in (self.template, self.color, self.languages):
            field.textChanged.connect(self._invalidate)
        for number in (self.threshold, self.tolerance):
            number.valueChanged.connect(self._invalidate)
        self.engine.currentIndexChanged.connect(self._invalidate)
        self.digits.toggled.connect(self._invalidate)
        return self.options

    def _button(self, key: str, action: Callable[[], object]) -> QPushButton:
        button = QPushButton()
        button.clicked.connect(action)
        self._buttons.append((button, key))
        return button

    def _text(self, key: str) -> str:
        return _TEXT[key][self.english()]

    def translate(self) -> None:
        for label, key in self._labels:
            label.setText(self._text(key))
            if (buddy := label.buddy()) is not None:
                buddy.setAccessibleName(self._text(key))
        for button, key in self._buttons:
            button.setText(self._text(key))
        self.digits.setText(self._text("digits"))
        for widget, key in (
            (self.windows, "window"),
            (self.methods, "method"),
            (self.operations, "operation"),
            (self.output, "result"),
            (self.preview, "preview"),
            (self.result, "result"),
        ):
            widget.setAccessibleName(self._text(key))
        self.windows.setPlaceholderText(self._text("choose"))
        self.output.setTabText(0, self._text("result"))
        self.code.setAccessibleName("Python")
        for field in self.region:
            field.setSuffix(" px")
        for index, key in enumerate(_OPERATIONS):
            self.operations.setItemText(index, self._text(key))
        if (
            self.current is not None
            and self.result.toPlainText()
            and self.status_key == "region_help"
        ):
            self._show_result(self.current)
        self._show_status()
        self._show_coordinates()

    def selected_candidate(self) -> WindowCandidate | None:
        return self._candidate()

    def _candidate(self) -> WindowCandidate | None:
        index = self.windows.currentIndex()
        return self.candidates[index] if 0 <= index < len(self.candidates) else None

    def _controls(self) -> None:
        selected = self._candidate() is not None
        frame = self.current is not None and not self.busy
        for widget in (self.windows, self.methods, self.refresh, self.operations, self.options):
            widget.setEnabled(not self.busy)
        self.capture_button.setEnabled(selected and not self.busy)
        self.stop.setEnabled(self.busy and not self.cancel.is_set())
        self.test.setEnabled(frame)
        self.build.setEnabled(selected and not self.busy)
        self.copy.setEnabled(bool(self.code.toPlainText()) and not self.busy)
        self.insert_button.setEnabled(self.copy.isEnabled())
        for region_control in (*self.region, self.whole, self.preview):
            region_control.setEnabled(frame)

    def _status(self, key: str, detail: str = "") -> None:
        self.status_key, self.status_detail = key, detail
        self._show_status()

    def _show_status(self) -> None:
        self.status.setText(
            "  ".join(filter(None, (self._text(self.status_key), self.status_detail)))
        )

    def _show_coordinates(self) -> None:
        if self.current is None:
            self.coordinates.clear()
            return
        bounds = self.current.bounds
        x, y, width, height = self.preview.selection or (0, 0, bounds.width, bounds.height)
        self.coordinates.setText(
            f"{self._text('frame_px')} ({x}, {y}) · {width} × {height} px\n"
            f"{self._text('screen_px')} ({bounds.left + x}, {bounds.top + y}) · "
            f"{self.current.window.window.dpi} DPI"
        )

    def _invalidate(self) -> None:
        self.code.clear()
        self.result.clear()
        self.preview.boxes = ()
        self.preview.update()
        self._controls()

    def _reset(self) -> None:
        self.current = None
        self.preview.selection = None
        self.preview.set_frame(QImage())
        self.result.clear()
        self._invalidate()
        self._show_coordinates()
        candidate = self._candidate()
        self.target_changed.emit(self.windows.currentText() if candidate else "")
        self._status("ready" if candidate else "idle")

    def _reset_region(self) -> None:
        if self.current is None:
            return
        bounds = self.current.bounds
        self._region_selected((0, 0, bounds.width, bounds.height))

    def _region_selected(self, area: Area) -> None:
        with ExitStack() as stack:
            for field, value in zip(self.region, area, strict=True):
                stack.enter_context(QSignalBlocker(field))
                field.setValue(value)
        self._update_region()

    def _update_region(self) -> None:
        if self.current is None:
            return
        x, y, width, height = (field.value() for field in self.region)
        bounds = self.current.bounds
        self.preview.selection = (
            None
            if (x, y, width, height) == (0, 0, bounds.width, bounds.height)
            else (x, y, width, height)
        )
        self._invalidate()
        self._show_coordinates()

    def _area(self) -> Area | None:
        selection = self.preview.selection
        if selection and self.current:
            x, y, width, height = selection
            bounds = self.current.bounds
            if x + width > bounds.width or y + height > bounds.height:
                self._status("invalid_region")
                raise ValueError
        return selection

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, self._text("template"), "", "BMP (*.bmp)")
        if path:
            self.template.setText(path)

    def _command(self) -> Command:
        key = _OPERATIONS[self.operations.currentIndex()]
        if key == "template":
            path = self.template.text().strip()
            if not path:
                self._status("no_template")
                raise ValueError
            return Command(key, template=path, threshold=self.threshold.value())
        if key == "color":
            value = self.color.text()
            if re.fullmatch(r"#[\da-fA-F]{6}", value, re.ASCII) is None:
                self._status("invalid_color")
                raise ValueError
            color = (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
            return Command(key, color=color, tolerance=self.tolerance.value())
        if key == "ocr":
            languages = tuple(self.languages.text().split())
            engine = "tesseract" if self.engine.currentIndex() == 0 else "windows"
            return Command(key, languages=languages, engine=engine, digits=self.digits.isChecked())
        return Command(key)

    def refresh_windows(self) -> None:
        self._submit("list", list_windows)

    def capture(self) -> None:
        candidate = self._candidate()
        if candidate is not None:
            self._submit(
                "capture",
                partial(
                    inspect_window,
                    candidate,
                    _METHODS[self.methods.currentIndex()],
                    None,
                    Command("capture"),
                    self.cancel,
                ),
            )

    def test_frame(self) -> None:
        candidate = self._candidate()
        if candidate is None or self.current is None:
            return
        try:
            area, command = self._area(), self._command()
        except ValueError:
            return
        self._submit(
            "test",
            partial(
                inspect_window,
                candidate,
                _METHODS[self.methods.currentIndex()],
                area,
                command,
                self.cancel,
                expected=self.current.bounds,
                expected_dpi=self.current.window.window.dpi,
            ),
        )

    def benchmark_task(self) -> WindowBenchmark | None:
        candidate = self._candidate()
        if candidate is None or self.busy:
            return None
        area, command = self._area(), self._command()
        return WindowBenchmark(
            candidate,
            _METHODS[self.methods.currentIndex()],
            area,
            command,
            self.current.bounds if self.current else None,
            self.current.window.window.dpi if self.current else None,
        )

    def build_command(self) -> None:
        candidate = self._candidate()
        if candidate is None:
            return
        try:
            area, command = self._area(), self._command()
        except ValueError:
            return
        self.code.setPlainText(
            python_source(
                candidate.title,
                candidate.process.pid,
                _METHODS[self.methods.currentIndex()],
                area,
                command,
            )
        )
        self.output.setCurrentWidget(self.code)
        self._controls()

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.code.toPlainText())

    def _insert(self) -> None:
        if not self.insert(self.code.toPlainText()):
            self._status("no_editor")

    def _submit(self, kind: str, operation: Callable[[], object]) -> None:
        if self.busy or self.closed:
            return
        self.busy = True
        self.cancel.clear()
        self._status("busy")
        self._controls()
        self.pool.start(partial(self._work, kind, operation))

    def _cancel(self) -> None:
        self.cancel.set()
        self._controls()

    def _work(self, kind: str, operation: Callable[[], object]) -> None:
        try:
            result = operation()
        except Exception as error:
            result = error
        self.delivered.emit(kind, result)

    def _receive(self, kind: str, result: object) -> None:
        self.busy = False
        if self.closed:
            return
        if isinstance(result, tuple):
            self._apply_windows(result)
        elif isinstance(result, Preview):
            self._apply_preview(kind, result)
        elif isinstance(result, Exception):
            unavailable = isinstance(result, WindowError) and result.code in (
                ErrorCode.TARGET_UNAVAILABLE,
                ErrorCode.ACCESS_DENIED,
            )
            if kind == "capture" or unavailable:
                self._reset()
            if isinstance(result, CaptureError) and result.attempts:
                self.result.setPlainText(self._methods_text(result.attempts))
            else:
                self.result.setPlainText(str(result))
            self.preview.boxes = ()
            self.preview.update()
            self.output.setCurrentWidget(self.result)
            self._status("unavailable" if unavailable else "result")
        self._controls()

    def _apply_windows(self, candidates: tuple[WindowCandidate, ...]) -> None:
        old = self._candidate()
        self.candidates = candidates
        current = -1
        with QSignalBlocker(self.windows):
            self.windows.clear()
            for index, item in enumerate(candidates):
                self.windows.addItem(
                    f"{item.title}  ·  PID {item.process.pid}  ·  0x{item.handle:X}"
                )
                if old is not None and old.same_owner(item) and old.title == item.title:
                    current = index
            self.windows.setCurrentIndex(current)
        self._reset()

    @staticmethod
    def _methods_text(attempts: tuple[CaptureAttempt, ...]) -> str:
        return "\n".join(
            f"{item.method}: {item.error.code} · {item.error.message}"
            if item.error
            else item.method
            for item in attempts
        )

    def _apply_preview(self, kind: str, preview: Preview) -> None:
        self.current = preview
        size = preview.descriptor
        if kind == "capture":
            for field, minimum, maximum in zip(
                self.region,
                (0, 0, 1, 1),
                (size.width - 1, size.height - 1, size.width, size.height),
                strict=True,
            ):
                with QSignalBlocker(field):
                    field.setRange(minimum, maximum)
            self._reset_region()
        image = QImage(
            preview.pixels, size.width, size.height, size.stride_bytes, QImage.Format.Format_RGB32
        )
        self.preview.set_frame(image, preview.boxes)
        self._show_coordinates()
        self._show_result(preview)
        self.output.setCurrentWidget(self.result)
        self._status("region_help")

    def _show_result(self, preview: Preview) -> None:
        self.result.setPlainText(
            "\n".join(
                filter(
                    None,
                    (
                        self._text(preview.outcome),
                        preview.detail,
                        self._methods_text(preview.methods),
                    ),
                )
            )
        )

    def shutdown(self) -> None:
        self.closed = True
        self.cancel.set()
