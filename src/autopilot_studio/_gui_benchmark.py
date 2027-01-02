"""Mini-benchmark controls for the performance panel."""

from collections.abc import Callable
from functools import partial
from threading import Event

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ._gui_tool_commands import WindowBenchmark
from ._mini_benchmark import (
    SAMPLES,
    Assessment,
    BenchmarkResult,
    Observation,
    assess,
    measure,
    synthetic_search,
)
from .ipc import JsonObject
from .performance import PROFILES, ResourceLimits

_TEXT = {
    "task": ("Задача для мини-бенчмарка", "Mini-benchmark task"),
    "tools": ("Операция из «Инструментов»", "Current Tools operation"),
    "fixture": ("Тестовый поиск цвета", "Synthetic color search"),
    "goal": ("Цель, операций/с", "Target operations/s"),
    "start": ("Проверить максимальный профиль", "Check maximum profile"),
    "cancel": ("Отменить замер", "Cancel measurement"),
    "copy": ("Заполнить поля рекомендацией", "Fill fields with recommendation"),
    "idle": (
        "Запустите мини-бенчмарк для выбранной задачи.",
        "Run the mini-benchmark for the selected task.",
    ),
    "running": ("Идёт прогрев и замер…", "Warming up and measuring…"),
    "prepare": (
        "Выберите окно и настройте операцию в «Инструментах».",
        "Select a window and configure the operation in Tools.",
    ),
    "suitable": ("Подходит для проверенной задачи", "Suitable for the measured task"),
    "limited": ("Ограничено", "Limited"),
    "insufficient": ("Данных недостаточно", "Insufficient data"),
    "within_budget": (
        "Замер уложился в заданную частоту, доступной памяти достаточно для расчётного бюджета.",
        "Measurements met the target rate and available memory meets the estimated budget.",
    ),
    "latency": (
        "p95 превышает бюджет одной операции при заданной частоте.",
        "p95 exceeds the per-operation budget at the target rate.",
    ),
    "memory": (
        "Мало свободной RAM для кеша максимального профиля и рабочих копий кадра.",
        "Available RAM is below the maximum profile cache and working-frame estimate.",
    ),
    "frame_size": (
        "Кадр превышает лимит кеша экземпляра. Уменьшите захватываемую область.",
        "The frame exceeds the per-run cache limit. Use a smaller capture area.",
    ),
    "gpu_missing": (
        "Аппаратный GPU для выбранного метода не обнаружен.",
        "No hardware GPU was detected for the measured method.",
    ),
    "hardware_unknown": (
        "Не хватает данных о доступных ресурсах.",
        "Available hardware resources could not be determined.",
    ),
    "unstable": (
        "Результат операции или метод захвата изменялся между попытками.",
        "The operation result or capture backend changed between attempts.",
    ),
    "incomplete": (
        "Серия замеров не завершилась. Проверьте окно, параметры и локальные адаптеры.",
        "The series did not complete. Check the window, settings and local adapters.",
    ),
    "execution_timeout": (
        "Истёк срок операции или серии.",
        "The operation or series reached its deadline.",
    ),
    "frame_memory_limit": (
        "Операция превысила лимит кеша кадров.",
        "The operation exceeded the frame cache limit.",
    ),
    "unsupported": (
        "Выбранная операция недоступна на этом стенде.",
        "The selected operation is unavailable on this system.",
    ),
    "cancelled": ("Замер отменён.", "Measurement cancelled."),
    "counts": (
        "Успешные попытки {}/{} · цель {} оп./с",
        "Successful attempts {}/{} · target {} ops/s",
    ),
    "timing": (
        "Медиана {:.2f} мс · p95 {:.2f} мс · CPU процесса {:.2f} мс",
        "Median {:.2f} ms · p95 {:.2f} ms · process CPU {:.2f} ms",
    ),
    "suggestion": (
        "Рекомендация: {} FPS, кеш {} МиБ, параллелизм {}.",
        "Suggested limits: {} FPS, {} MiB cache, up to {} runs.",
    ),
    "capture": ("Захват", "Capture"),
    "template": ("Поиск шаблона", "Template search"),
    "color": ("Поиск цвета", "Color search"),
    "ocr": ("OCR", "OCR"),
}


class _BenchmarkDelivery(QObject):
    delivered = Signal(object)


class BenchmarkPanel(QWidget):
    def __init__(
        self,
        language: Callable[[], str],
        task: Callable[[], WindowBenchmark | None],
        hardware: Callable[[], JsonObject],
        fill: Callable[[ResourceLimits], None],
    ) -> None:
        super().__init__()
        self.language, self.task, self.hardware, self.fill = language, task, hardware, fill
        self.cancelled = Event()
        self.closed = self.busy = False
        self.result: tuple[str, str, int, BenchmarkResult, Assessment] | None = None
        self.message = "idle"
        self.scenario = QComboBox()
        for key in ("tools", "fixture"):
            self.scenario.addItem("", key)
        self.goal = QSpinBox()
        self.goal.setRange(1, PROFILES["maximum"].fps)
        self.goal.setValue(PROFILES["maximum"].fps)
        self.task_label, self.goal_label = QLabel(), QLabel()
        self.report = QLabel()
        self.report.setTextFormat(Qt.TextFormat.PlainText)
        self.report.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.report.setWordWrap(True)
        self.start, self.stop, self.copy = QPushButton(), QPushButton(), QPushButton()
        self.start.clicked.connect(self._start)
        self.stop.clicked.connect(self.cancelled.set)
        self.copy.clicked.connect(self._copy)
        self.scenario.currentIndexChanged.connect(self._reset)
        self.goal.valueChanged.connect(self._reset)
        self._delivery = _BenchmarkDelivery()
        self._delivery.delivered.connect(self._receive)
        form = QFormLayout()
        form.addRow(self.task_label, self.scenario)
        form.addRow(self.goal_label, self.goal)
        self.task_label.setBuddy(self.scenario)
        self.goal_label.setBuddy(self.goal)
        controls = QHBoxLayout()
        controls.addWidget(self.start)
        controls.addWidget(self.stop)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(controls)
        layout.addWidget(self.report)
        layout.addWidget(self.copy)
        self.translate()

    def text(self, key: str) -> str:
        return _TEXT[key][self.language() == "en"]

    def translate(self) -> None:
        self.task_label.setText(self.text("task"))
        self.goal_label.setText(self.text("goal"))
        for index in range(self.scenario.count()):
            self.scenario.setItemText(index, self.text(self.scenario.itemData(index)))
        self.start.setText(self.text("start"))
        self.stop.setText(self.text("cancel"))
        self.copy.setText(self.text("copy"))
        self._render()

    def _render(self) -> None:
        for widget in (self.scenario, self.goal, self.start):
            widget.setEnabled(not self.busy)
        self.stop.setEnabled(self.busy)
        self.copy.setEnabled(bool(self.result and self.result[-1].recommendation))
        if self.result is None:
            self.report.setText(self.text(self.message))
            return
        name, window, goal, result, verdict = self.result
        lines = [
            " · ".join(filter(None, (self.text(name), window, self.text(verdict.status)))),
            self.text("counts").format(len(result.durations_ms), SAMPLES, goal),
        ]
        if result.p95_ms is not None:
            lines.append(self.text("timing").format(result.median_ms, result.p95_ms, result.cpu_ms))
        lines.extend(self.text(reason) for reason in verdict.reasons)
        if (limits := verdict.recommendation) is not None:
            lines.append(self.text("suggestion").format(limits.fps, limits.cache_mib, limits.runs))
        self.report.setText("\n".join(lines))

    def _reset(self) -> None:
        self.result = None
        self.message = "idle"
        self._render()

    def _start(self) -> None:
        if self.closed or self.busy:
            return
        self._reset()
        name, window = "fixture", ""
        if self.scenario.currentData() == "tools":
            try:
                task = self.task()
            except ValueError:
                task = None
            if task is None:
                self.message = "prepare"
                self._render()
                return
            operation = task.operation()
            name, window = task.command.operation, task.candidate.title
        else:
            operation = synthetic_search()
        self.cancelled.clear()
        self.busy = True
        self.message = "running"
        self._render()
        QThreadPool.globalInstance().start(
            partial(self._work, operation, name, window, self.goal.value(), self.hardware())
        )

    def _work(
        self,
        operation: Callable[[float, Event], Observation],
        name: str,
        window: str,
        goal: int,
        hardware: JsonObject,
    ) -> None:
        result = measure(operation, self.cancelled)
        cores, available, adapters = (
            hardware.get(key) for key in ("cores", "available", "adapters")
        )
        verdict = assess(
            result,
            goal,
            cores=cores if type(cores) is int else None,
            available=available if type(available) is int else None,
            gpu=bool(adapters) if isinstance(adapters, list) else None,
        )
        if not self.closed:
            self._delivery.delivered.emit((name, window, goal, result, verdict))

    def _receive(self, data: tuple[str, str, int, BenchmarkResult, Assessment]) -> None:
        if not self.closed:
            self.busy = False
            self.result = data
            self._render()

    def _copy(self) -> None:
        if self.result is not None and (limits := self.result[-1].recommendation) is not None:
            self.fill(limits)

    def shutdown(self) -> None:
        self.closed = True
        self.cancelled.set()
