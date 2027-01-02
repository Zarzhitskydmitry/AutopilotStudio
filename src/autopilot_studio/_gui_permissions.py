"""Run permission drafts and the dispatcher's value-free audit."""

from collections.abc import Callable
from datetime import datetime
from math import ceil
from time import monotonic, time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ._permissions import TrustMode
from ._project_state import parse_grants
from .dispatcher import _desktop_grant
from .ipc import JsonObject, JsonValue

_RIGHTS = ("read", "write", "publish", "subscribe")
_TEXT = {
    "draft": ("Разрешения на следующий запуск", "Permissions for the next run"),
    "current": ("Выбранный экземпляр", "Selected instance"),
    "subject": ("Скрипт или профиль", "Script or profile"),
    "no_subject": ("Выберите скрипт или проект.", "Choose a script or project."),
    "scope": ("Проект / Скрипт", "Project / Script"),
    "profile": ("Режим доверия", "Trust mode"),
    "restricted": ("Ограниченный", "Restricted"),
    "user": ("Пользовательский", "User"),
    "trusted": ("Доверенный", "Trusted"),
    "restricted_info": (
        "Прямые операции ограничивает Windows. Нужны проверенная сборка Windows и настроенный архив CPython.",
        "Windows restricts direct operations. A verified Windows build and configured CPython archive are required.",
    ),
    "user_info": (
        "Гранты действуют на API. Прямые вызовы выполняются с вашими правами Windows.",
        "Grants apply to the API. Direct calls have your Windows permissions.",
    ),
    "trusted_info": (
        "Скрипт получит обычные права вашей учётной записи Windows. Запускайте только доверенный код.",
        "The script gets your Windows account permissions. Run only code you trust.",
    ),
    "ttl": ("Срок гранта", "Grant lifetime"),
    "seconds": (" с", " s"),
    "session": ("До завершения", "Until run ends"),
    "data": ("Общие данные проекта", "Shared project data"),
    "namespaces": ("Пространства через запятую", "Comma-separated namespaces"),
    "read": ("Чтение", "Read"),
    "write": ("Запись", "Write"),
    "publish": ("Публикация", "Publish"),
    "subscribe": ("Подписка", "Subscribe"),
    "input": ("Разрешить ввод", "Allow physical input"),
    "capture": ("Разрешить захват", "Allow capture"),
    "window": ("Точный заголовок окна", "Exact window title"),
    "region": ("Область x, y, ширина, высота", "Region x, y, width, height"),
    "export": ("Путь экспорта кадра", "Frame export path"),
    "invalid": (
        "Проверьте пространства, операции и точные границы запрашиваемого доступа.",
        "Check the namespaces, operations, and exact bounds of the requested access.",
    ),
    "nothing": ("Гранты не запрошены", "No grants requested"),
    "availability": (
        "Файлы, сеть, запуск программ, внешние AI и секреты через эту панель недоступны. "
        "Политика плагинов появится вместе с менеджером плагинов.",
        "Files, network, program launch, external AI, and secrets are unavailable in this panel. "
        "Plugin permissions will be available with the plugin manager.",
    ),
    "windows": ("Ограничения Windows", "Windows restrictions"),
    "windows_help": (
        "Для ограниченного режима используйте проверенную конфигурацию Windows и архив CPython по QA.md. "
        "При отказе защиты Windows проверьте настройки в «Безопасность Windows» или обратитесь к администратору. "
        "Для ввода и захвата укажите точный заголовок своего окна. Защищённые, повышенные и системные окна "
        "могут оставаться недоступны. Приложение не изменяет настройки защиты.",
        "For restricted mode, use a verified Windows configuration and the CPython archive described in QA.md. "
        "If Windows blocks an operation, inspect Windows Security or consult your administrator. "
        "For input and capture, use the exact title of your own window. Protected, elevated, and system windows "
        "may remain unavailable. The application does not modify Windows protection settings.",
    ),
    "status": ("Экземпляр {} · {} · {}", "Instance {} · {} · {}"),
    "active": ("Действуют", "Active"),
    "expired": ("Истекли", "Expired"),
    "revoked": ("Отозваны", "Revoked"),
    "closed": ("Запуск завершён", "Run ended"),
    "issued": ("Выдано", "Granted"),
    "allowed": ("Разрешено", "Allowed"),
    "denied": ("Отказано", "Denied"),
    "run": ("Запуск", "Run"),
    "project": ("Данные проекта", "Project data"),
    "desktop": ("Рабочий стол", "Desktop"),
    "secret": ("Секреты", "Secrets"),
    "restart": ("Перезапуск", "Restart"),
    "unknown": ("Неизвестно", "Unknown"),
    "audit": ("Журнал разрешений", "Permission audit"),
    "no_run": (
        "Выберите экземпляр, чтобы посмотреть его разрешения.",
        "Select an instance to inspect its permissions.",
    ),
    "revoke": ("Отозвать права экземпляра", "Revoke instance permissions"),
    "revoke_confirm": (
        "Отозвать права экземпляра {}? Уже выполненные действия сохранятся.",
        "Revoke permissions for instance {}? Completed actions will remain.",
    ),
    "denied_notice": (
        "Отказ в доступе: {}. Проверьте границы и срок гранта. "
        "Чтобы выдать дополнительный доступ, настройте грант и подтвердите новый запуск.",
        "Access denied: {}. Check the grant scope and lifetime. "
        "Configure a grant and confirm a new run to allow additional access.",
    ),
    "expired_notice": ("Срок разрешений экземпляра истёк.", "The instance permissions expired."),
    "revoked_notice": ("Разрешения экземпляра отозваны.", "The instance permissions were revoked."),
    "summary": ("Режим: {}\n{}\nСрок: {}\n{}", "Mode: {}\n{}\nLifetime: {}\n{}"),
}


class PermissionPanel(QScrollArea):
    notify = Signal(str)
    revoke_requested = Signal()

    def __init__(self, language: Callable[[], str]) -> None:
        super().__init__()
        self.language = language
        self.subject: tuple[str, ...] = ()
        self.status: JsonObject = {}
        self.identity = ""
        self.seen: dict[str, tuple[str, str]] = {}
        self.notice: tuple[str, str] | None = None

        self.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        self.draft = QGroupBox()
        self.current = QGroupBox()
        layout.addWidget(self.draft)
        layout.addWidget(self.current)
        self.setWidget(body)

        form = QFormLayout(self.draft)
        self.labels = {}
        self.context = self._label()
        self.profile = QComboBox()
        self.ttl = QSpinBox()
        self.ttl.setRange(0, 86400)
        self.data = QCheckBox()
        self.namespaces = QLineEdit()
        self.rights = {right: QCheckBox() for right in _RIGHTS}
        self.input = QCheckBox()
        self.capture = QCheckBox()
        self.title = QLineEdit()
        self.region = QLineEdit()
        self.export = QLineEdit()
        self.mode_note = self._label()
        self.availability = self._label()
        self.help = QPushButton()
        self.windows_note = self._label()
        self.windows_note.hide()
        self.help.setCheckable(True)
        self.help.toggled.connect(self.windows_note.setVisible)
        checks = QHBoxLayout()
        for checkbox in self.rights.values():
            checks.addWidget(checkbox)
        desktop = QHBoxLayout()
        desktop.addWidget(self.input)
        desktop.addWidget(self.capture)
        for key, widget in (
            ("subject", self.context),
            ("profile", self.profile),
            ("ttl", self.ttl),
            ("namespaces", self.namespaces),
            ("window", self.title),
            ("region", self.region),
            ("export", self.export),
        ):
            label = self._label()
            label.setBuddy(widget)
            self.labels[key] = label
        form.addRow(self.labels["subject"], self.context)
        form.addRow(self.labels["profile"], self.profile)
        form.addRow(self.mode_note)
        form.addRow(self.labels["ttl"], self.ttl)
        form.addRow(self.data)
        form.addRow(self.labels["namespaces"], self.namespaces)
        form.addRow(checks)
        form.addRow(desktop)
        form.addRow(self.labels["window"], self.title)
        form.addRow(self.labels["region"], self.region)
        form.addRow(self.labels["export"], self.export)
        form.addRow(self.availability)
        form.addRow(self.help)
        form.addRow(self.windows_note)

        current = QVBoxLayout(self.current)
        self.current_state = self._label()
        self.current_grants = self._label()
        self.feedback = self._label()
        self.audit = QPlainTextEdit()
        self.audit.setReadOnly(True)
        self.audit.setMinimumHeight(90)
        self.audit.setMaximumBlockCount(64)
        self.revoke = QPushButton()
        self.revoke.clicked.connect(self.revoke_requested)
        for control in (
            self.current_state,
            self.current_grants,
            self.feedback,
            self.audit,
            self.revoke,
        ):
            current.addWidget(control)
        self.profile.currentIndexChanged.connect(self._controls)
        for checkbox in (self.data, self.input, self.capture):
            checkbox.toggled.connect(self._controls)
        self.translate()
        self._reset()

    @staticmethod
    def _label() -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def text(self, key: str) -> str:
        return _TEXT.get(key, _TEXT["unknown"])[self.language() == "en"]

    def mode(self) -> TrustMode:
        return TrustMode(self.profile.currentData() or TrustMode.TRUSTED)

    def set_subject(self, subject: tuple[str, ...]) -> None:
        if subject != self.subject:
            self.subject = subject
            self._reset()

    def _reset(self) -> None:
        self.profile.setCurrentIndex(self.profile.findData(TrustMode.TRUSTED.value))
        self.ttl.setValue(0)
        for checkbox in (self.data, self.input, self.capture, *self.rights.values()):
            checkbox.setChecked(checkbox is self.rights["read"])
        for field in (self.namespaces, self.title, self.region, self.export):
            field.clear()
        self._controls()

    def _controls(self) -> None:
        parts = self.subject[2:] if self.subject[:1] == ("project",) else self.subject[1:]
        self.context.setText(" · ".join(parts) or self.text("no_subject"))
        self.mode_note.setText(self.text(f"{self.mode().value}_info"))
        self.namespaces.setEnabled(self.data.isChecked())
        for checkbox in self.rights.values():
            checkbox.setEnabled(self.data.isChecked())
        self.title.setEnabled(self.input.isChecked() or self.capture.isChecked())
        self.region.setEnabled(self.capture.isChecked())
        self.export.setEnabled(self.capture.isChecked())

    def translate(self) -> None:
        mode = self.mode()
        self.profile.blockSignals(True)
        self.profile.clear()
        for option in TrustMode:
            self.profile.addItem(self.text(option.value), option.value)
        self.profile.setCurrentIndex(self.profile.findData(mode.value))
        self.profile.blockSignals(False)
        for key, label in self.labels.items():
            label.setText(self.text(key))
        self.draft.setTitle(self.text("draft"))
        self.current.setTitle(self.text("current"))
        self.profile.setAccessibleName(self.text("profile"))
        self.ttl.setAccessibleName(self.text("ttl"))
        self.ttl.setSuffix(self.text("seconds"))
        self.ttl.setSpecialValueText(self.text("session"))
        for key, checkbox in {
            **self.rights,
            "data": self.data,
            "input": self.input,
            "capture": self.capture,
        }.items():
            checkbox.setText(self.text(key))
        self.availability.setText(self.text("availability"))
        self.help.setText(self.text("windows"))
        self.windows_note.setText(self.text("windows_help"))
        self.audit.setAccessibleName(self.text("audit"))
        self.revoke.setText(self.text("revoke"))
        self._controls()
        self._render()

    def launch_permissions(self) -> tuple[JsonObject, str]:
        args: JsonObject = {}
        mode = self.mode()
        if mode is not TrustMode.TRUSTED:
            args["trust_mode"] = mode.value
        if mode is TrustMode.USER:
            args["confirm_user"] = True
        if self.ttl.value():
            args["grant_ttl"] = self.ttl.value()
        grants: JsonObject = {}
        if self.data.isChecked():
            rights: list[JsonValue] = [
                key for key, checkbox in self.rights.items() if checkbox.isChecked()
            ]
            names = [name.strip() for name in self.namespaces.text().split(",")]
            if len(names) != len(set(names)):
                raise ValueError(self.text("invalid"))
            grants = {name: rights for name in names}
            parse_grants(grants)
            args["grants"] = grants

        desktop: JsonObject = {}
        if self.input.isChecked() or self.capture.isChecked():
            title = self.title.text()
            desktop = {
                "titles": [title],
                "input": self.input.isChecked(),
                "capture": self.capture.isChecked(),
            }
            if self.capture.isChecked() and self.region.text():
                desktop["regions"] = {title: [int(part) for part in self.region.text().split(",")]}
            if self.capture.isChecked() and self.export.text():
                desktop["exports"] = [self.export.text()]
            _desktop_grant(desktop)
            args["desktop"] = desktop
        summary = self.text("summary").format(
            self.text(mode.value),
            self.text(f"{mode.value}_info"),
            self._duration(self.ttl.value() or None),
            self._describe(grants, desktop),
        )
        return args, summary

    def _duration(self, seconds: JsonValue) -> str:
        if isinstance(seconds, (int, float)):
            return f"{ceil(seconds)}{self.text('seconds')}"
        return self.text("session")

    def _describe(self, grants: JsonValue, desktop: JsonValue) -> str:
        lines = []
        if isinstance(grants, dict):
            for name, rights in grants.items():
                if isinstance(rights, list):
                    lines.append(
                        f"{name} · " + ", ".join(self.text(str(right)) for right in rights)
                    )
        if isinstance(desktop, dict):
            scopes = desktop.get("titles")
            if isinstance(scopes, list) and scopes:
                actions = [self.text(key) for key in ("input", "capture") if desktop.get(key)]
                lines.append(", ".join(str(item) for item in scopes) + " · " + ", ".join(actions))
            regions = desktop.get("regions")
            if isinstance(regions, dict):
                lines.extend(
                    f"{self.text('region')} · {title} · {area}" for title, area in regions.items()
                )
            exports = desktop.get("exports")
            if isinstance(exports, list):
                lines.extend(f"{self.text('export')} · {path}" for path in exports)
        return "\n".join(lines) or self.text("nothing")

    def update_status(self, identity: str, status: JsonObject) -> None:
        if self.identity != identity:
            self.notice = None
        self.identity, self.status = identity, status
        state = status.get("state")
        events = status.get("audit")
        if state in ("expired", "revoked"):
            self.notice = (f"{state}_notice", "run")
        elif isinstance(events, list):
            denied = next(
                (
                    row
                    for row in reversed(events)
                    if isinstance(row, dict) and row.get("event") == "denied"
                ),
                None,
            )
            if denied is not None:
                self.notice = ("denied_notice", str(denied.get("operation")))
        if identity and self.notice is not None and self.seen.get(identity) != self.notice:
            if identity not in self.seen and len(self.seen) >= 128:
                del self.seen[next(iter(self.seen))]
            self.seen[identity] = self.notice
            self.notify.emit(self._notice_text())
        self._render()

    def _notice_text(self) -> str:
        return self.text(self.notice[0]).format(self.text(self.notice[1])) if self.notice else ""

    def _render(self) -> None:
        status = self.status
        self.revoke.setEnabled(bool(status) and status.get("state") == "active")
        if status:
            self.current_state.setText(
                self.text("status").format(
                    str(status.get("instance_id", ""))[:8],
                    self.text(str(status.get("mode"))),
                    f"{self.text(str(status.get('state')))} · {self._duration(status.get('seconds_remaining'))}",
                )
            )
            self.current_grants.setText(
                self._describe(status.get("namespaces"), status.get("desktop"))
            )
        else:
            self.current_state.setText(self.text("no_run"))
            self.current_grants.clear()
        self.feedback.setText(self._notice_text())
        lines = []
        events = status.get("audit")
        if isinstance(events, list):
            for row in events:
                if isinstance(row, dict):
                    at = row.get("at")
                    moment = (
                        datetime.fromtimestamp(time() - (monotonic() - at)).strftime("%H:%M:%S")
                        if isinstance(at, (int, float))
                        else ""
                    )
                    lines.append(
                        f"{moment}  {self.text(str(row.get('event')))}  ·  {self.text(str(row.get('operation')))}"
                    )
        journal = "\n".join(lines)
        if journal != self.audit.toPlainText():
            self.audit.setPlainText(journal)
