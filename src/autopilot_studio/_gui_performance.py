"""Hardware telemetry and dispatcher resource settings in the workspace."""

from collections.abc import Callable
from functools import partial

from PySide6.QtCore import QObject, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ._gui_benchmark import BenchmarkPanel
from ._gui_tool_commands import WindowBenchmark
from .contracts import RunError
from .dispatcher import RuntimeClient
from .ipc import JsonObject, JsonValue
from .performance import LIMITS, MIB, PROFILES, ResourceLimits, adaptive_profile, resource_limits

_TEXT = {
    "eco": ("Экономичный", "Eco"),
    "balanced": ("Сбалансированный", "Balanced"),
    "maximum": ("Максимальный", "Maximum"),
    "adaptive": ("Адаптивный", "Adaptive"),
    "eco_help": (
        "Меньше нагрузка и параллелизм. Подходит для ВМ и фоновых задач.",
        "Lower load and concurrency. Suitable for VMs and background tasks.",
    ),
    "balanced_help": (
        "Компромисс скорости и ресурсов для большинства задач.",
        "A speed and resource trade-off for most tasks.",
    ),
    "maximum_help": (
        "Выше пределы FPS и кеша для тяжёлого распознавания. Выше нагрузка и расход памяти.",
        "Higher FPS and cache limits for heavy recognition. Uses more resources.",
    ),
    "adaptive_help": (
        "Подбирает настройки по доступным ядрам, памяти и GPU при выборе профиля.",
        "Chooses limits from available cores, memory and GPU when selected.",
    ),
    "fps": ("Предел кадров/с", "Capture FPS limit"),
    "cache_mib": ("Кеш кадров, МиБ", "Frame cache, MiB"),
    "owner_mib": ("Кеш на экземпляр, МиБ", "Frame cache per run, MiB"),
    "runs": ("Активные экземпляры", "Active runs"),
    "workers": ("Потоки брокера", "Broker threads"),
    "monitor_ms": ("Интервал измерения, мс", "Sample interval, ms"),
    "cpu_percent": ("CPU на экземпляр, % (0 — без лимита)", "CPU per run, % (0 — unlimited)"),
    "ram_mib": ("Память на экземпляр, МиБ (0 — без лимита)", "Memory per run, MiB (0 — unlimited)"),
    "ocr_threads": ("Потоки Tesseract/OpenMP (0 — авто)", "Tesseract/OpenMP threads (0 — auto)"),
    "gpu": ("Разрешить GPU-захват через брокер", "Allow GPU capture through the broker"),
    "apply": ("Применить к диспетчеру", "Apply to dispatcher"),
    "applied": ("Лимиты применены.", "Limits applied."),
    "invalid": ("Проверьте пределы ресурсов и кеша.", "Check the resource and cache limits."),
    "busy": (
        "Лимиты применяются после завершения всех экземпляров.",
        "Apply limits after all runs finish.",
    ),
    "unavailable": ("Не удалось получить данные диспетчера.", "Dispatcher data is unavailable."),
    "unknown": ("Нет данных", "Unavailable"),
    "no_gpu": ("Аппаратный GPU не обнаружен", "No hardware GPU detected"),
    "selected": ("Выбранный экземпляр", "Selected run"),
    "cores": ("логических ядер", "logical cores"),
    "free": ("доступно", "available"),
    "effective": ("Действующие лимиты", "Effective limits"),
    "mib": ("МиБ", "MiB"),
}


class _PerformanceDelivery(QObject):
    delivered = Signal(str, object)


class PerformancePanel(QScrollArea):
    def __init__(
        self,
        namespace: str,
        language: Callable[[], str],
        selected: Callable[[], str],
        benchmark_task: Callable[[], WindowBenchmark | None] = lambda: None,
    ) -> None:
        super().__init__()
        self.namespace, self.language, self.selected = namespace, language, selected
        self.closed = self.pending = self.initialized = False
        self.hardware: JsonObject = {}
        self.effective: JsonObject = {}
        self.preset = QComboBox()
        self.description, self.notice = QLabel(), QLabel()
        for label in (self.description, self.notice):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.metrics = QPlainTextEdit()
        self.metrics.setReadOnly(True)
        self.metrics.setMinimumHeight(155)
        self.benchmark = BenchmarkPanel(
            language, benchmark_task, lambda: self.hardware, self._set_fields
        )
        self.gpu = QCheckBox()
        self.apply = QPushButton()
        self.fields, self.labels = {}, {}
        form = QFormLayout()
        for name, bounds in LIMITS.items():
            field, label = QSpinBox(), QLabel()
            field.setRange(*bounds)
            label.setBuddy(field)
            self.fields[name], self.labels[name] = field, label
            form.addRow(label, field)
        column = QVBoxLayout()
        column.addWidget(self.preset)
        column.addWidget(self.description)
        column.addLayout(form)
        column.addWidget(self.gpu)
        column.addWidget(self.apply)
        column.addWidget(self.notice)
        layout = QHBoxLayout()
        layout.addLayout(column)
        measurements = QVBoxLayout()
        measurements.addWidget(self.metrics, 1)
        measurements.addWidget(self.benchmark)
        layout.addLayout(measurements, 1)
        content = QWidget()
        content.setLayout(layout)
        self.setWidget(content)
        self.setWidgetResizable(True)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.preset.currentIndexChanged.connect(self._preset_changed)
        self.apply.clicked.connect(self._apply)
        # Worker completion can arrive after the dock's native widget was destroyed.
        self._delivery = _PerformanceDelivery()
        self._delivery.delivered.connect(self._receive)
        self.translate()
        self._preset_changed()

    def text(self, key: str) -> str:
        return _TEXT[key][self.language() == "en"]

    def translate(self) -> None:
        if self.preset.count() == 0:
            for name in (*PROFILES, "adaptive"):
                self.preset.addItem("", name)
            self.preset.setCurrentIndex(1)
        for index in range(self.preset.count()):
            self.preset.setItemText(index, self.text(self.preset.itemData(index)))
        for name, label in self.labels.items():
            label.setText(self.text(name))
        self.description.setText(self.text(f"{self.preset.currentData()}_help"))
        self.gpu.setText(self.text("gpu"))
        self.apply.setText(self.text("apply"))
        self.benchmark.translate()
        self._render()

    def _set_fields(self, limits: ResourceLimits) -> None:
        for name, field in self.fields.items():
            field.setValue(getattr(limits, name))
        self.gpu.setChecked(limits.gpu)

    def _preset_changed(self) -> None:
        name = self.preset.currentData()
        base = PROFILES.get(name)
        if base is None:
            cores, memory, gpus = (
                self.hardware.get(key) for key in ("cores", "available", "adapters")
            )
            base = adaptive_profile(
                cores if type(cores) is int else None,
                memory if type(memory) is int else None,
                bool(gpus) if isinstance(gpus, list) else None,
            )
        self._set_fields(base)
        self.description.setText(self.text(f"{name}_help"))

    def visible(self, visible: bool) -> None:
        if visible and not self.closed:
            self.refresh()
            self.timer.start()
        else:
            self.timer.stop()

    def refresh(self) -> None:
        self._submit("performance", {})

    def _apply(self) -> None:
        try:
            overrides: JsonObject = {name: field.value() for name, field in self.fields.items()}
            overrides["gpu"] = self.gpu.isChecked()
            limits = resource_limits(ResourceLimits(), overrides)
        except ValueError:
            self.notice.setText(self.text("invalid"))
            return
        self._submit("performance.configure", limits.wire())

    def _submit(self, operation: str, data: JsonObject) -> None:
        if self.pending or self.closed:
            return
        self.pending = True
        self.apply.setEnabled(False)
        QThreadPool.globalInstance().start(partial(self._work, operation, data))

    def _work(self, operation: str, data: JsonObject) -> None:
        try:
            with RuntimeClient(namespace=self.namespace, timeout=2) as client:
                result: object = client.call(operation, data, timeout=2)
        except (OSError, RunError, ValueError) as error:
            result = error
        if not self.closed:
            self._delivery.delivered.emit(operation, result)

    def _receive(self, operation: str, result: object) -> None:
        self.pending = False
        if self.closed:
            return
        self.apply.setEnabled(True)
        if not isinstance(result, dict):
            self.notice.setText(
                self.text(
                    "busy"
                    if operation.endswith("configure") and isinstance(result, RunError)
                    else "unavailable"
                )
            )
            return
        if operation == "performance.configure":
            self.notice.setText(self.text("applied"))
            self.effective = result
        else:
            self.hardware = result["hardware"]
            self.effective = result["limits"]
            if not self.initialized:
                self._set_fields(resource_limits(ResourceLimits(), self.effective))
                self.initialized = True
        if (
            isinstance(interval := self.effective.get("monitor_ms"), int)
            and self.timer.interval() != interval
        ):
            self.timer.setInterval(interval)
        self._render()

    def _render(self) -> None:
        def display(value: JsonValue, unit: str = "", divisor: int = 1) -> str:
            if isinstance(value, (int, float)):
                return f"{value / divisor:g}{unit}"
            return str(value) if value is not None else self.text("unknown")

        def mib(value: JsonValue) -> str:
            return display(value, f" {self.text('mib')}", MIB)

        h = self.hardware
        lines = [
            f"CPU · {display(h.get('cpu_name'))} · {display(h.get('cores'))} {self.text('cores')} · {display(h.get('cpu'), '%')}",
            f"RAM · {mib(h.get('available'))} {self.text('free')} / {mib(h.get('total'))}",
            f"GPU · {display(h.get('gpu'), '%')}",
        ]
        adapters = h.get("adapters")
        if adapters == []:
            lines.append(self.text("no_gpu"))
        if isinstance(adapters, list):
            for adapter in adapters:
                if isinstance(adapter, dict):
                    lines.append(
                        f"{display(adapter.get('name'))} · VRAM {mib(adapter.get('vram'))}"
                    )
        runs = h.get("runs")
        if isinstance(runs, dict) and isinstance(run := runs.get(self.selected()), dict):
            lines.extend(
                (
                    "",
                    self.text("selected"),
                    f"CPU {display(run.get('cpu'), '%')} · RAM {mib(run.get('ram'))} · GPU {display(run.get('gpu'), '%')}",
                )
            )
        if self.effective:
            lines.extend(("", self.text("effective")))
            lines.extend(
                f"{self.text(name)} · {self.effective[name]}"
                for name in LIMITS
                if name in self.effective
            )
        rendered = "\n".join(lines)
        if self.metrics.toPlainText() != rendered:
            self.metrics.setPlainText(rendered)

    def shutdown(self) -> None:
        self.closed = True
        self.timer.stop()
        self.benchmark.shutdown()
