"""Local PySide6 workspace shell. The headless API and CLI need no Qt imports."""

import hashlib
import sys
from dataclasses import dataclass
from functools import partial
from html import escape
from pathlib import Path
from typing import Final
from uuid import uuid4

from PySide6.QtCore import QByteArray, QSettings, QSignalBlocker, Qt
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ._gui_diagnostics import DiagnosticViews
from ._gui_editor import PythonEditor
from ._gui_errors import ErrorPanel
from ._gui_help import HelpPanel
from ._gui_performance import PerformancePanel
from ._gui_permissions import PermissionPanel
from ._gui_plugins import PluginDialog
from ._gui_runtime import RunPanel
from ._gui_tools import ToolsPanel
from ._permissions import TrustMode
from ._project_environment import ProjectEnvironment
from ._project_files import LOCK, MANIFEST, read_bytes, write_bytes
from .contracts import RunError
from .ipc import JsonObject, JsonValue
from .plugin_manager import PluginManager
from .projects import AutosaveBuffer, Project, ProjectError, Source

_AREA = Qt.DockWidgetArea
_VERSION: Final = 1
_MODES = ("basic", "advanced")
_LANGUAGES = ("ru", "en")
_PANELS = {
    "project": (_AREA.LeftDockWidgetArea, True),
    "target": (_AREA.RightDockWidgetArea, True),
    "runs": (_AREA.BottomDockWidgetArea, True),
    "journal": (_AREA.BottomDockWidgetArea, True),
    "permissions": (_AREA.BottomDockWidgetArea, True),
    "errors": (_AREA.BottomDockWidgetArea, True),
    "performance": (_AREA.BottomDockWidgetArea, True),
    "debugger": (_AREA.RightDockWidgetArea, False),
    "profiler": (_AREA.BottomDockWidgetArea, False),
    "diagnostics": (_AREA.BottomDockWidgetArea, False),
}
_PAGES = ("editor", "tools", "help")
_TEXT = {
    "file": ("Файл", "File"),
    "view": ("Вид", "View"),
    "panels": ("Панели", "Panels"),
    "pages": ("Вкладки", "Tabs"),
    "mode": ("Режим", "Mode"),
    "language": ("Язык", "Language"),
    "basic": ("Базовый", "Basic"),
    "advanced": ("Расширенный", "Advanced"),
    "exit": ("Выход", "Exit"),
    "close_tab": ("Закрыть вкладку", "Close tab"),
    "reset": ("Сбросить раскладку", "Reset layout"),
    "saved_error": ("Не удалось сохранить раскладку.", "Could not save the layout."),
    "editor": ("Редактор", "Editor"),
    "tools": ("Инструменты", "Tools"),
    "help": ("Справка", "Help"),
    "plugins": ("Плагины…", "Plugins…"),
    "project": ("Проект", "Project"),
    "target": ("Целевое окно", "Target window"),
    "runs": ("Экземпляры", "Instances"),
    "journal": ("Журнал", "Journal"),
    "permissions": ("Разрешения", "Permissions"),
    "errors": ("Ошибки", "Errors"),
    "performance": ("Производительность", "Performance"),
    "error_stack": ("Стек и переменные ошибки", "Error stack and variables"),
    "error_notice": (
        "Новые ошибки запуска: {}. Откройте панель «Ошибки».",
        "New run errors: {}. Open the Errors panel.",
    ),
    "error_empty": ("Выберите экземпляр с ошибкой.", "Select a failed run."),
    "error_cleaned": ("Очистка ресурсов подтверждена.", "Resource cleanup confirmed."),
    "error_cleanup_unknown": (
        "Очистка ресурсов не подтверждена.",
        "Resource cleanup could not be confirmed.",
    ),
    "error_source_script": ("Запуск", "Run"),
    "error_source_window": ("Окно", "Window"),
    "error_source_ocr": ("OCR", "OCR"),
    "error_no_stack": ("Стек рабочего процесса недоступен.", "Worker stack unavailable."),
    "error_choose_window": (
        "Для снимка выберите окно в «Инструментах».",
        "Choose a window in Tools to take a screenshot.",
    ),
    "error_screenshot": ("Сохранить снимок…", "Save screenshot…"),
    "error_consent": (
        "Снять клиентскую область окна «{}» (PID {}) сейчас и сохранить PNG в {}?\n"
        "На снимке могут быть конфиденциальные данные.",
        "Capture the current client area of ‘{}’ (PID {}) and save a PNG to {}?\n"
        "The image may contain sensitive information.",
    ),
    "error_bad_destination": (
        "Выберите новый PNG на локальном диске.",
        "Choose a new PNG on a local drive.",
    ),
    "error_saving": ("Сохраняется снимок окна…", "Saving the window screenshot…"),
    "error_saved": ("Снимок сохранён локально.", "Screenshot saved locally."),
    "error_screenshot_failed": (
        "Не удалось сохранить снимок. Проверьте выбранное окно и путь.",
        "Could not save the screenshot. Check the selected window and path.",
    ),
    "debugger": ("Отладчик", "Debugger"),
    "profiler": ("Профилировщик", "Profiler"),
    "diagnostics": ("Диагностика", "Diagnostics"),
    "project_body": ("Проект не открыт", "No project open"),
    "target_body": ("Окно не выбрано", "No window selected"),
    "runs_body": ("Нет активных запусков", "No active runs"),
    "journal_body": ("Журнал пуст", "No journal entries"),
    "permissions_body": ("Разрешения запуска", "Run permissions"),
    "debugger_body": ("Нет сеанса отладки", "No debugging session"),
    "profiler_body": ("Нет данных профилирования", "No profiling data"),
    "diagnostics_body": ("Нет диагностических сообщений", "No diagnostics"),
    "editor_body": (
        "Создайте проект или откройте файл Python.",
        "Create a project or open a Python file.",
    ),
    "open_tools": ("Выбрать окно…", "Choose window…"),
    "no_tabs": ("Нет открытых вкладок", "No open tabs"),
    "open_editor": ("Открыть редактор", "Open editor"),
    "new_project": ("Новый проект…", "New project…"),
    "open_project": ("Открыть проект…", "Open project…"),
    "open_script": ("Открыть файл Python…", "Open Python file…"),
    "new_file": ("Новый файл проекта…", "New project file…"),
    "save_file": ("Сохранить файл", "Save file"),
    "refresh_project": ("Обновить файлы проекта", "Refresh project files"),
    "new_relative": ("Путь внутри проекта", "Path within project"),
    "python_files": ("Файлы Python (*.py)", "Python files (*.py)"),
    "project_error": (
        "Операция с файлом проекта недоступна.",
        "The project file operation is unavailable.",
    ),
    "file_exists": ("Файл уже существует.", "The file already exists."),
    "save_conflict": (
        "Файл изменился на диске. Изменения оставлены в редакторе.",
        "The file changed on disk. Your edits are still in the editor.",
    ),
    "unsaved": ("Сохранить изменения в {}?", "Save changes to {}?"),
    "restore_draft": (
        "Загрузить черновик файла {} в редактор?",
        "Load the draft of {} into the editor?",
    ),
    "draft_conflict": (
        "Черновик и сохранённый файл {} различаются. Черновик сохранён отдельно.",
        "The draft and saved file for {} have diverged. The draft is kept separately.",
    ),
    "find": ("Найти в файле", "Find in file"),
    "find_next": ("Следующее", "Find next"),
    "no_match": ("Совпадений нет", "No matches"),
    "syntax": ("Строка {}, столбец {}: {}", "Line {}, column {}: {}"),
    "profile": ("Профиль", "Profile"),
    "launch": ("Запустить", "Run"),
    "pause": ("Пауза", "Pause"),
    "resume": ("Продолжить", "Resume"),
    "stop": ("Остановить", "Stop"),
    "force_stop": ("Прервать", "Force stop"),
    "restart": ("Перезапустить", "Restart"),
    "refresh": ("Обновить", "Refresh"),
    "emergency": ("Остановить все", "Stop all"),
    "allow_launch": ("Разрешить запуски", "Allow launches"),
    "allow_prompt": (
        "Разрешить новые запуски после аварийной остановки?",
        "Allow new launches after the emergency stop?",
    ),
    "launch_prompt": ("Запустить скрипт {}?", "Run script {}?"),
    "permissions_inactive": (
        "Разрешения уже не действуют.",
        "The permissions are already inactive.",
    ),
    "env_prepare": (
        "При первом запуске будет создано окружение проекта.",
        "The project environment will be created on first run.",
    ),
    "command_pending": ("Команда обрабатывается…", "Command pending…"),
    "command_done": ("Команда выполнена", "Command completed"),
    "runtime_idle": ("Диспетчер не запущен", "Dispatcher is not running"),
    "runtime_error": ("Команда диспетчера недоступна.", "The dispatcher operation is unavailable."),
    "runtime_lost": (
        "Связь с диспетчером потеряна. Проверьте состояние запуска.",
        "Connection to the dispatcher lost. Check the run state.",
    ),
    "runtime_reconnected": ("Подключён новый диспетчер.", "Connected to a new dispatcher."),
    "runtime_restored": ("Связь с диспетчером восстановлена.", "Dispatcher connection restored."),
    "run_name": ("Скрипт", "Script"),
    "run_state": ("Состояние", "State"),
    "run_id": ("Экземпляр", "Instance"),
    "run_fallback": ("Скрипт", "Script"),
    "run_elapsed": ("Время: {:.1f} с", "Elapsed: {:.1f} s"),
    "run_pid": ("PID: {}", "PID: {}"),
    "run_exit_code": ("Код выхода: {}", "Exit code: {}"),
    "no_run_selected": (
        "Выберите экземпляр для просмотра журнала.",
        "Select an instance to view its journal.",
    ),
    "state_starting": ("Запускается", "Starting"),
    "state_running": ("Выполняется", "Running"),
    "state_pausing": ("Пауза ожидается", "Pause pending"),
    "state_paused": ("На паузе", "Paused"),
    "state_stopping": ("Останавливается", "Stopping"),
    "state_stopped": ("Остановлен", "Stopped"),
    "state_failed": ("Ошибка", "Failed"),
    "debug_start": ("Запустить с отладчиком", "Debug run"),
    "profile_start": ("Запустить профилирование", "Profile run"),
    "breakpoint": ("Точка останова", "Toggle breakpoint"),
    "continue": ("Продолжить", "Continue"),
    "into": ("Шаг внутрь", "Step into"),
    "over": ("Шаг через", "Step over"),
    "out": ("Шаг наружу", "Step out"),
    "frame_name": ("Кадр / переменная", "Frame / variable"),
    "frame_value": ("Строка / значение", "Line / value"),
    "debug_paused": ("Остановлено в отладчике", "Paused in debugger"),
    "debug_running": ("Сеанс отладки", "Debug session"),
    "debug_failure": ("Стек ошибки", "Exception stack"),
    "function": ("Функция", "Function"),
    "line": ("Строка", "Line"),
    "calls": ("Вызовы", "Calls"),
    "self_ms": ("Своё время, мс", "Self time, ms"),
    "total_ms": ("Общее время, мс", "Total time, ms"),
}
_USER = Qt.ItemDataRole.UserRole


@dataclass
class _Document:
    path: Path
    name: str
    project: Project | None
    revision: str
    saved: str
    crlf: bool
    bom: bool
    autosave: AutosaveBuffer | None

    def serialize(self, text: str) -> str:
        body = text.replace("\n", "\r\n") if self.crlf else text
        return ("\ufeff" if self.bom else "") + body


def _read_script(path: Path) -> Source:
    data = read_bytes(path)
    return Source(data.decode("utf-8"), hashlib.sha256(data).hexdigest())


class Workspace(QMainWindow):
    """Two independent dock arrangements with shared tabs and language."""

    def __init__(self, settings: QSettings, *, namespace: str = "runtime") -> None:
        super().__init__()
        self.settings = settings
        self.mode = self._choice("mode", _MODES)
        self.language = self._choice("language", _LANGUAGES)
        self.project: Project | None = None
        self.open_documents: dict[PythonEditor, _Document] = {}
        self.standalone_id = str(uuid4())
        self.runtime = RunPanel(self._text, namespace)
        self.permissions = PermissionPanel(lambda: self.language)
        self.runtime.permissions_changed.connect(self.permissions.update_status)
        self.permissions.notify.connect(
            lambda message: self.statusBar().showMessage(message, 12000)
        )
        self.permissions.revoke_requested.connect(self._revoke_permissions)
        self.runtime.buttons["permissions"].clicked.connect(self._show_permissions)
        self.runtime.profiles.currentTextChanged.connect(self._active_document)
        self.diagnostic_views = DiagnosticViews(self.runtime, self._text)
        self.diagnostic_views.actions["debug_start"].clicked.connect(
            lambda: self.launch(mode="debug")
        )
        self.diagnostic_views.actions["profile_start"].clicked.connect(
            lambda: self.launch(mode="profile")
        )
        self.runtime.buttons["launch"].clicked.connect(self.launch)
        self.runtime.buttons["emergency"].clicked.connect(
            partial(self.runtime.submit, "emergency-stop", {})
        )
        self.runtime.buttons["allow_launch"].clicked.connect(self._allow_launch)
        self.setWindowTitle("AutoPilot Studio")
        self.resize(1120, 720)
        font = self.font()
        if 0 < font.pointSizeF() < 10:
            font.setPointSizeF(10)
            self.setFont(font)
        self.setDockOptions(
            QMainWindow.DockOption.AllowTabbedDocks | QMainWindow.DockOption.AllowNestedDocks
        )
        self.tabs = QTabWidget()
        self.tabs.setMovable(True)
        self.tabs.setTabsClosable(True)
        self.tabs.tabCloseRequested.connect(self.close_page)
        self.pages: dict[str, QWidget] = {}
        self.page_labels: dict[str, QLabel] = {}
        self.page_actions: dict[str, QAction] = {}
        self.docks: dict[str, QDockWidget] = {}
        self.dock_labels: dict[str, QLabel] = {}
        self.stack = QStackedWidget()
        self.stack.addWidget(self.tabs)
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addStretch()
        self.empty_label = QLabel()
        empty_layout.addWidget(self.empty_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.empty_button = QPushButton()
        self.empty_button.clicked.connect(partial(self.open_page, "editor"))
        empty_layout.addWidget(self.empty_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch()
        self.stack.addWidget(empty)
        self.setCentralWidget(self.stack)
        self.plugin_manager = PluginManager()
        self.plugin_dialog: PluginDialog | None = None
        self._build_navigation()
        self.tools = ToolsPanel(lambda: self.language == "en", self._insert_tool_code)
        self.errors = ErrorPanel(self.runtime, self.tools.selected_candidate, self._confirm)
        self.performance = PerformancePanel(
            namespace, lambda: self.language, self.runtime.selected_id, self.tools.benchmark_task
        )
        self.runtime.buttons["performance"].clicked.connect(partial(self._show_dock, "performance"))
        self.errors.notice.connect(lambda message: self.statusBar().showMessage(message, 12000))
        self.errors.journal.clicked.connect(partial(self._show_dock, "journal"))
        self.runtime.buttons["errors"].clicked.connect(self._show_errors)
        self.help_panel = HelpPanel(lambda: self.language == "en")

        for key in _PAGES:
            page = QWidget()
            page.setObjectName(key)
            layout = QVBoxLayout(page)
            layout.setContentsMargins(18, 18, 18, 18)
            if key == "editor":
                self.page_labels[key] = self._label(layout)
                self._build_editor(layout)
            elif key == "tools":
                layout.addWidget(self.tools)
            else:
                layout.addWidget(self.help_panel)
            self.pages[key] = page
        for key in _PANELS:
            dock = QDockWidget(self)
            dock.setObjectName(f"panel.{key}")
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.setContentsMargins(14, 14, 14, 14)
            self.dock_labels[key] = self._label(layout)
            if key == "project":
                self.project_tree = QTreeWidget()
                self.project_tree.setHeaderHidden(True)
                self.project_tree.itemActivated.connect(self._activate_tree_file)
                layout.addWidget(self.project_tree)
                self.project_tree.hide()
            elif key == "target":
                self.dock_labels[key].setTextFormat(Qt.TextFormat.PlainText)
                self.target_button = QPushButton()
                self.target_button.clicked.connect(partial(self.open_page, "tools"))
                self.tools.target_changed.connect(self._show_tool_target)
                layout.addWidget(self.target_button)
                layout.addStretch()
            elif key == "runs":
                self.dock_labels[key].hide()
                layout.addWidget(self.runtime)
            elif key == "journal":
                self.dock_labels[key].hide()
                layout.addWidget(self.runtime.journal_panel)
            elif key == "permissions":
                self.dock_labels[key].hide()
                layout.addWidget(self.permissions)
            elif key == "errors":
                self.dock_labels[key].hide()
                layout.addWidget(self.errors)
            elif key == "performance":
                self.dock_labels[key].hide()
                layout.addWidget(self.performance)
                dock.visibilityChanged.connect(self.performance.visible)
            elif key in ("debugger", "profiler"):
                self.dock_labels[key].hide()
                layout.addWidget(getattr(self.diagnostic_views, key))
            else:
                layout.addStretch()
            dock.setWidget(content)
            self.docks[key] = dock
            self.panels_menu.addAction(dock.toggleViewAction())

        self._translate()
        geometry = settings.value("geometry")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
        self._restore_layout()
        stored = settings.value("tabs", ["editor"])
        for key in stored if isinstance(stored, list) else ["editor"]:
            if isinstance(key, str) and key in self.pages:
                self.open_page(key)
        selected = settings.value("current_tab")
        if isinstance(selected, str) and selected in self.pages:
            index = self.tabs.indexOf(self.pages[selected])
            if index >= 0:
                self.tabs.setCurrentIndex(index)
        self._sync_tabs()
        self._active_document()

    def _choice(self, key: str, values: tuple[str, ...]) -> str:
        value = self.settings.value(key)
        return value if isinstance(value, str) and value in values else values[0]

    @staticmethod
    def _label(layout: QVBoxLayout) -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        return label

    def _build_navigation(self) -> None:
        self.file_menu = self.menuBar().addMenu("")
        self.project_actions: dict[str, QAction] = {}
        for key, handler in (
            ("new_project", self._choose_new_project),
            ("open_project", self._choose_project),
            ("open_script", self._choose_script),
            ("new_file", self._choose_new_file),
            ("save_file", self.save_current),
            ("refresh_project", self.refresh_project),
        ):
            self.project_actions[key] = self.file_menu.addAction("", handler)
        self.project_actions["open_script"].setShortcut(QKeySequence.StandardKey.Open)
        self.project_actions["save_file"].setShortcut(QKeySequence.StandardKey.Save)
        self.file_menu.addSeparator()
        self.plugin_action = self.file_menu.addAction("", self._show_plugins)
        self.breakpoint_action = self.file_menu.addAction("", self._toggle_breakpoint)
        self.breakpoint_action.setShortcut(QKeySequence("F9"))
        self.exit_action = self.file_menu.addAction("", self.close)
        self.exit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.view_menu = self.menuBar().addMenu("")
        self.pages_menu = self.view_menu.addMenu("")
        for key in _PAGES:
            self.page_actions[key] = self.pages_menu.addAction("", partial(self.open_page, key))
        self.page_actions["help"].setShortcut(QKeySequence.StandardKey.HelpContents)
        self.close_action = QAction(self)
        self.close_action.setShortcut(QKeySequence.StandardKey.Close)
        self.close_action.triggered.connect(self._close_current)
        self.file_menu.insertAction(self.exit_action, self.close_action)
        self.panels_menu = self.view_menu.addMenu("")
        self.reset_action = self.view_menu.addAction("", self.reset_layout)
        toolbar = QToolBar(self)
        toolbar.setObjectName("workspace.controls")
        toolbar.setMovable(False)
        toolbar.setContentsMargins(8, 4, 8, 4)
        self.addToolBar(toolbar)
        for key in _PAGES:
            toolbar.addAction(self.page_actions[key])
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)
        self.mode_label, self.language_label = QLabel(), QLabel()
        self.mode_picker, self.language_picker = QComboBox(), QComboBox()
        self.mode_picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for label, picker in (
            (self.mode_label, self.mode_picker),
            (self.language_label, self.language_picker),
        ):
            label.setContentsMargins(8, 0, 5, 0)
            label.setBuddy(picker)
            toolbar.addWidget(label)
            toolbar.addWidget(picker)
        self.mode_picker.currentIndexChanged.connect(lambda index: self.set_mode(_MODES[index]))
        self.language_picker.currentIndexChanged.connect(
            lambda index: self.set_language(_LANGUAGES[index])
        )

    def _text(self, key: str) -> str:
        return _TEXT[key][self.language == "en"]

    def _translate(self) -> None:
        self.file_menu.setTitle(self._text("file"))
        self.view_menu.setTitle(self._text("view"))
        self.panels_menu.setTitle(self._text("panels"))
        self.pages_menu.setTitle(self._text("pages"))
        self.exit_action.setText(self._text("exit"))
        self.close_action.setText(self._text("close_tab"))
        self.plugin_action.setText(self._text("plugins"))
        self.reset_action.setText(self._text("reset"))
        for key, action in self.project_actions.items():
            action.setText(self._text(key))
        self.project_tree.setAccessibleName(self._text("project"))
        self.documents.setAccessibleName(self._text("editor"))
        self.find_field.setPlaceholderText(self._text("find"))
        self.find_field.setAccessibleName(self._text("find"))
        self.find_button.setText(self._text("find_next"))
        self.runtime.translate()
        self.permissions.translate()
        self.errors.translate()
        self.performance.translate()
        self.diagnostic_views.translate()
        self.tools.translate()
        self.help_panel.translate()
        self.target_button.setText(self._text("open_tools"))
        self.breakpoint_action.setText(self._text("breakpoint"))
        self.empty_label.setText(self._text("no_tabs"))
        self.empty_button.setText(self._text("open_editor"))
        self.mode_label.setText(self._text("mode"))
        self.language_label.setText(self._text("language"))
        self.mode_picker.setAccessibleName(self._text("mode"))
        self.language_picker.setAccessibleName(self._text("language"))
        with QSignalBlocker(self.mode_picker), QSignalBlocker(self.language_picker):
            self.mode_picker.clear()
            self.mode_picker.addItems([self._text(key) for key in _MODES])
            self.mode_picker.setCurrentIndex(_MODES.index(self.mode))
            self.language_picker.clear()
            self.language_picker.addItems(["Русский", "English"])
            self.language_picker.setCurrentIndex(_LANGUAGES.index(self.language))
        for key, dock in self.docks.items():
            dock.setWindowTitle(self._text(key))
            label = self.dock_labels[key]
            if not label.isHidden():
                label.setText(self._text(f"{key}_body"))
        for key, page in self.pages.items():
            if key in self.page_labels:
                self.page_labels[key].setText(self._text(f"{key}_body"))
            self.page_actions[key].setText(self._text(key))
            index = self.tabs.indexOf(page)
            if index >= 0:
                self.tabs.setTabText(index, self._text(key))
        if self.project is not None:
            self.dock_labels["project"].setText(self.project.manifest.name)
        self._show_tool_target(self.tools.windows.currentText())
        self._show_diagnostic()

    def _show_tool_target(self, title: str) -> None:
        self.dock_labels["target"].setText(title or self._text("target_body"))
        self.errors.target_changed()

    def _insert_tool_code(self, source: str) -> bool:
        editor = self.documents.currentWidget()
        if (
            not isinstance(editor, PythonEditor)
            or editor.isReadOnly()
            or self.open_documents[editor].path.suffix.lower() != ".py"
        ):
            return False
        cursor = editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(("\n\n" if not editor.document().isEmpty() else "") + source)
        editor.setTextCursor(cursor)
        self.open_page("editor")
        editor.setFocus()
        return True

    def _build_editor(self, layout: QVBoxLayout) -> None:
        self.documents = QTabWidget()
        self.documents.setMovable(True)
        self.documents.setTabsClosable(True)
        self.documents.tabCloseRequested.connect(self._close_document)
        self.documents.currentChanged.connect(self._active_document)
        self.find_field = QLineEdit()
        self.find_button = QPushButton()
        self.find_field.returnPressed.connect(self.find_next)
        self.find_button.clicked.connect(self.find_next)
        self.find_row = QWidget()
        controls = QHBoxLayout(self.find_row)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(self.find_field)
        controls.addWidget(self.find_button)
        find_action = QAction(self)
        find_action.setShortcut(QKeySequence.StandardKey.Find)
        find_action.triggered.connect(self._find_focus)
        self.addAction(find_action)
        self.diagnostic = self._label(layout)
        self.diagnostic.hide()
        layout.addWidget(self.find_row)
        layout.addWidget(self.documents, 1)

    def _find_focus(self) -> None:
        if self.documents.count():
            self.open_page("editor")
            self.find_field.setFocus()
            self.find_field.selectAll()

    def _toggle_breakpoint(self) -> None:
        editor = self.documents.currentWidget()
        if isinstance(editor, PythonEditor):
            editor.toggle_breakpoint()

    def find_next(self) -> None:
        editor = self.documents.currentWidget()
        query = self.find_field.text()
        if not isinstance(editor, PythonEditor) or not query:
            return
        cursor = editor.textCursor()
        if editor.find(query):
            return
        editor.moveCursor(QTextCursor.MoveOperation.Start)
        if not editor.find(query):
            editor.setTextCursor(cursor)
            self._notice(self._text("no_match"))

    def _notice(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)

    def _file_error(self, error: BaseException) -> None:
        self._notice(str(error) if isinstance(error, RunError) else self._text("project_error"))

    def _choose_new_project(self) -> None:
        name, _ = QFileDialog.getSaveFileName(self, self._text("new_project"))
        if name:
            self.load_project(Path(name), create=True)

    def _choose_project(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, self._text("open_project"))
        if folder:
            self.load_project(Path(folder))

    def _choose_script(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, self._text("open_script"), "", self._text("python_files")
        )
        if name:
            try:
                path = Path(name).resolve(strict=True)
                project = self.project
                if project is not None and path.is_relative_to(project.root):
                    self.open_file(path, project, path.relative_to(project.root).as_posix())
                elif path.suffix.lower() == ".py":
                    self.open_file(path)
                else:
                    self._notice(self._text("project_error"))
            except (OSError, ProjectError) as error:
                self._file_error(error)

    def _choose_new_file(self) -> None:
        project = self.project
        if project is None:
            return
        name, accepted = QInputDialog.getText(
            self, self._text("new_file"), self._text("new_relative")
        )
        if not accepted or not name:
            return
        try:
            if project.path(name).exists():
                self._notice(self._text("file_exists"))
                return
            project.save(name, "")
            self.refresh_project()
            self.open_file(project.path(name), project, name)
        except (ProjectError, OSError, UnicodeError) as error:
            self._file_error(error)

    def load_project(self, path: Path, *, create: bool = False) -> None:
        try:
            discard = self._confirm_close(tuple(self.open_documents))
            if discard is None:
                return
            project = Project.create(path) if create else Project.open(path)
            self._discard_drafts(discard)
        except (ProjectError, OSError, UnicodeError) as error:
            self._file_error(error)
            return
        for editor in tuple(self.open_documents):
            self._remove_document(editor)
        self.project = project
        self.setWindowTitle(f"AutoPilot Studio — {project.manifest.name}")
        self.runtime.profiles.clear()
        self.runtime.profiles.addItems([name for name, _ in project.manifest.profiles])
        self.runtime.profiles.setCurrentText("default")
        self.refresh_project()
        profile = dict(project.manifest.profiles)[self.runtime.profiles.currentText()]
        try:
            self.open_file(project.path(profile.entry), project, profile.entry)
        except ProjectError as error:
            self._file_error(error)
        self._active_document()
        self.runtime.refresh()

    def refresh_project(self) -> None:
        project = self.project
        if project is None:
            return
        self.project_tree.clear()
        directories: dict[str, QTreeWidgetItem] = {}
        root = self.project_tree.invisibleRootItem()
        try:
            for name in project.files():
                if name in (MANIFEST, LOCK, ".gitignore"):
                    continue
                parent = root
                *folders, base = name.split("/")
                for index, folder in enumerate(folders, start=1):
                    key = "/".join(folders[:index])
                    if key not in directories:
                        directories[key] = QTreeWidgetItem(parent, [folder])
                    parent = directories[key]
                item = QTreeWidgetItem(parent, [base])
                item.setData(0, _USER, name)
        except OSError as error:
            self._file_error(error)
        self.project_tree.expandToDepth(0)
        self.project_tree.show()
        self.dock_labels["project"].setText(project.manifest.name)

    def _activate_tree_file(self, item: QTreeWidgetItem) -> None:
        name, project = item.data(0, _USER), self.project
        if not isinstance(name, str) or project is None:
            return
        try:
            self.open_file(project.path(name), project, name)
        except ProjectError as error:
            self._file_error(error)

    def open_file(self, path: Path, project: Project | None = None, name: str = "") -> None:
        name = name or path.name
        for editor, document in self.open_documents.items():
            if document.path == path:
                self.open_page("editor")
                self.documents.setCurrentWidget(editor)
                editor.setFocus()
                return
        try:
            source = project.read(name) if project is not None else _read_script(path)
            draft = project.draft(name) if project is not None else None
            autosave = (
                AutosaveBuffer(project, name, source.revision) if project is not None else None
            )
        except (ProjectError, UnicodeError, OSError) as error:
            self._file_error(error)
            return
        saved = source.text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        initial = saved
        if draft is not None:
            if draft.conflict:
                self._notice(self._text("draft_conflict").format(name))
                autosave = None
            elif self._confirm(self._text("restore_draft").format(name)):
                initial = (
                    draft.text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
                )
            else:
                autosave = None
        editor = PythonEditor(initial, python=path.suffix.lower() == ".py")
        editor.setAccessibleName(name)
        self.open_documents[editor] = _Document(
            path,
            name,
            project,
            source.revision,
            saved,
            "\r\n" in source.text and "\n" not in source.text.replace("\r\n", ""),
            source.text.startswith("\ufeff"),
            autosave,
        )
        editor.textChanged.connect(partial(self._edited, editor))
        editor.analysis_timer.timeout.connect(self._show_diagnostic)
        index = self.documents.addTab(editor, path.name)
        self.documents.setTabToolTip(index, str(path))
        self.documents.setCurrentIndex(index)
        self.open_page("editor")
        self._active_document()
        if initial != saved:
            self._edited(editor)
        editor.setFocus()

    def _edited(self, editor: PythonEditor) -> None:
        document = self.open_documents.get(editor)
        if document is None:
            return
        dirty = editor.toPlainText() != document.saved
        index = self.documents.indexOf(editor)
        self.documents.setTabText(index, document.path.name + (" *" if dirty else ""))
        if document.autosave is not None:
            if dirty:
                document.autosave.update(document.serialize(editor.toPlainText()))
            else:
                try:
                    document.autosave.discard()
                except (ProjectError, OSError) as error:
                    self._file_error(error)

    def _active_document(self) -> None:
        editor = self.documents.currentWidget()
        active = isinstance(editor, PythonEditor)
        self.documents.setVisible(active)
        self.find_row.setVisible(active)
        self.page_labels["editor"].setVisible(not active)
        self.project_actions["save_file"].setEnabled(active)
        for key in ("new_file", "refresh_project"):
            self.project_actions[key].setEnabled(self.project is not None)
        standalone = (
            isinstance(editor, PythonEditor) and self.open_documents[editor].project is None
        )
        self.runtime.profiles.setEnabled(self.project is not None and not standalone)
        self.permissions.set_subject(self._permission_subject())
        self.runtime.set_launch_ready(
            (isinstance(editor, PythonEditor) and editor.is_python)
            or (self.project is not None and not standalone)
        )
        self._show_diagnostic()

    def _permission_subject(self) -> tuple[str, ...]:
        editor = self.documents.currentWidget()
        active = self.open_documents[editor] if isinstance(editor, PythonEditor) else None
        project = active.project if active is not None else self.project
        if project is not None:
            profile = self.runtime.profiles.currentText()
            launch = dict(project.manifest.profiles).get(profile)
            if launch is not None:
                return (
                    "project",
                    str(project.manifest.project_id),
                    str(project.root),
                    profile,
                    launch.entry,
                )
            return ()
        return (
            ("script", str(active.path))
            if active is not None and isinstance(editor, PythonEditor) and editor.is_python
            else ()
        )

    def _show_diagnostic(self) -> None:
        editor = self.documents.currentWidget()
        error = editor.syntax_error if isinstance(editor, PythonEditor) else None
        text = self._text("syntax").format(error.lineno, error.offset, error.msg) if error else ""
        self.diagnostic.setText(text)
        self.diagnostic.setVisible(bool(text))
        if self.mode == "advanced":
            self.dock_labels["diagnostics"].setText(text or self._text("diagnostics_body"))

    def _save(self, editor: PythonEditor) -> bool:
        document = self.open_documents[editor]
        text = editor.toPlainText()
        if text == document.saved:
            return True
        project = document.project
        try:
            source = (
                project.read(document.name) if project is not None else _read_script(document.path)
            )
            if source.revision != document.revision:
                self._notice(self._text("save_conflict"))
                return False
            body = document.serialize(text)
            if project is not None:
                source = project.save(document.name, body)
            else:
                write_bytes(document.path.parent, document.path, body.encode("utf-8"))
                source = _read_script(document.path)
            document.revision, document.saved = source.revision, text
            editor.document().setModified(False)
            self.documents.setTabText(self.documents.indexOf(editor), document.path.name)
        except (OSError, UnicodeError, ProjectError) as error:
            self._file_error(error)
            return False
        if project is not None and document.autosave is not None:
            previous = document.autosave
            document.autosave = AutosaveBuffer(project, document.name, source.revision)
            try:
                previous.discard()
            except (OSError, ProjectError) as error:
                self._file_error(error)
        return True

    def save_current(self) -> None:
        editor = self.documents.currentWidget()
        if isinstance(editor, PythonEditor):
            self._save(editor)

    def _confirm(self, message: str) -> bool:
        return (
            QMessageBox.question(
                self,
                self.windowTitle(),
                f"<qt>{escape(message).replace(chr(10), '<br>')}</qt>",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _confirm_close(self, editors: tuple[PythonEditor, ...]) -> list[_Document] | None:
        discard = []
        for editor in editors:
            document = self.open_documents[editor]
            if editor.toPlainText() == document.saved:
                continue
            choice = QMessageBox.question(
                self,
                self.windowTitle(),
                self._text("unsaved").format(document.name),
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )
            if choice == QMessageBox.StandardButton.Save:
                if not self._save(editor):
                    return None
            elif choice == QMessageBox.StandardButton.Discard:
                discard.append(document)
            else:
                return None
        return discard

    @staticmethod
    def _discard_drafts(discard: list[_Document]) -> None:
        for document in discard:
            if document.autosave is not None:
                document.autosave.discard()

    def _can_close(self, editors: tuple[PythonEditor, ...]) -> bool:
        discard = self._confirm_close(editors)
        if discard is None:
            return False
        try:
            self._discard_drafts(discard)
        except (ProjectError, OSError) as error:
            self._file_error(error)
            return False
        return True

    def _close_document(self, index: int) -> None:
        editor = self.documents.widget(index)
        if isinstance(editor, PythonEditor) and self._can_close((editor,)):
            self._remove_document(editor)

    def _remove_document(self, editor: PythonEditor) -> None:
        self.documents.removeTab(self.documents.indexOf(editor))
        del self.open_documents[editor]
        editor.deleteLater()

    def _diagnostic_launch(self, mode: str, entry: Path) -> JsonObject:
        if mode == "run":
            return {}
        self.set_mode("advanced")
        dock = self.docks["debugger" if mode == "debug" else "profiler"]
        dock.show()
        dock.raise_()
        lines: list[JsonValue] = list(
            next(
                (
                    editor.breakpoint_lines()
                    for editor, doc in self.open_documents.items()
                    if mode == "debug" and doc.path == entry
                ),
                [],
            )
        )
        return {"diagnostic": mode, "breakpoints": lines}

    def launch(self, *, mode: str = "run") -> None:
        subject = self._permission_subject()
        if not subject:
            return
        self.permissions.set_subject(subject)
        try:
            grants, summary = self.permissions.launch_permissions()
        except ValueError:
            self.statusBar().showMessage(self.permissions.text("invalid"), 12000)
            self._show_permissions()
            return
        trust = self.permissions.mode()
        grants["trusted"] = trust is TrustMode.TRUSTED
        editor = self.documents.currentWidget()
        active = self.open_documents[editor] if isinstance(editor, PythonEditor) else None
        project = active.project if active is not None else self.project
        if project is None:
            if not isinstance(editor, PythonEditor) or not editor.is_python or active is None:
                return
            editor.analyze()
            self._show_diagnostic()
            if (
                editor.syntax_error is None
                and self._confirm(
                    self._text("launch_prompt").format(active.path) + "\n\n" + summary
                )
                and self._permission_subject() == subject
            ):
                if self._save(editor):
                    self.runtime.submit(
                        "start",
                        {
                            "script": str(active.path),
                            "project_id": self.standalone_id,
                            **grants,
                            "capture_output": mode == "run" and trust is not TrustMode.RESTRICTED,
                            **self._diagnostic_launch(mode, active.path),
                        },
                        active.path.name,
                    )
            return
        profile_name = self.runtime.profiles.currentText()
        profile = dict(project.manifest.profiles).get(profile_name)
        if profile is None:
            return
        try:
            entry = project.path(profile.entry)
            environment = ProjectEnvironment(project)
            prepare = (
                environment.create
                if trust is not TrustMode.RESTRICTED
                and profile.environment == "project"
                and not project.manifest.dependencies
                and not (project.root / LOCK).exists()
                and not environment.executable.exists()
                else None
            )
        except (ProjectError, OSError) as error:
            self._file_error(error)
            return
        for document_editor, document in self.open_documents.items():
            if document.path == entry:
                document_editor.analyze()
                if document_editor.syntax_error is not None:
                    self.documents.setCurrentWidget(document_editor)
                    self._show_diagnostic()
                    return
        prompt = self._text("launch_prompt").format(entry) + "\n\n" + summary
        if prepare is not None:
            prompt += "\n" + self._text("env_prepare")
        if not self._confirm(prompt) or self._permission_subject() != subject:
            return
        if not all(
            self._save(item) for item, doc in self.open_documents.items() if doc.project is project
        ):
            return
        self.runtime.submit(
            "start_project",
            {
                "root": str(project.root),
                "profile": profile_name,
                **grants,
                "capture_output": mode == "run"
                and not profile.secret_refs
                and trust is not TrustMode.RESTRICTED,
                **self._diagnostic_launch(mode, entry),
            },
            entry.name,
            prepare,
        )

    def _show_permissions(self) -> None:
        self._show_dock("permissions")

    def _show_errors(self) -> None:
        self.errors.select_latest()
        self._show_dock("errors")

    def _show_dock(self, name: str) -> None:
        self.docks[name].show()
        self.docks[name].raise_()

    def _revoke_permissions(self) -> None:
        instance = self.runtime.selected_id()
        if (
            not instance
            or self.permissions.status.get("instance_id") != instance
            or self.permissions.status.get("state") != "active"
        ):
            return
        if self._confirm(self.permissions.text("revoke_confirm").format(instance)):
            if self.runtime.selected_id() == instance:
                self.runtime.submit("revoke-permissions", {"instance_id": instance})

    def _allow_launch(self) -> None:
        if self._confirm(self._text("allow_prompt")):
            self.runtime.submit("allow-launch", {"confirm": True})

    def _refresh_plugin_help(self) -> None:
        try:
            plugins = self.plugin_manager.installed()
        except RunError, ValueError:
            return
        self.help_panel.set_installed_plugins([item.manifest for item in plugins.values()])

    def _show_plugins(self) -> None:
        if self.plugin_dialog is None or (
            not self.plugin_dialog.busy
            and self.plugin_dialog.windowTitle() != self._text("plugins").removesuffix("…")
        ):
            if self.plugin_dialog is not None:
                self.plugin_dialog.deleteLater()
            self.plugin_dialog = PluginDialog(
                self, self.plugin_manager, lambda: self.language == "en", self._confirm
            )
            self.plugin_dialog.changed.connect(self._refresh_plugin_help)
        self.plugin_dialog.refresh()
        self.plugin_dialog.show()
        self.plugin_dialog.raise_()

    def open_page(self, key: str) -> None:
        if key == "help":
            self._refresh_plugin_help()
        page = self.pages[key]
        index = self.tabs.indexOf(page)
        if index < 0:
            index = self.tabs.addTab(page, self._text(key))
        self.tabs.setCurrentIndex(index)
        self._sync_tabs()

    def close_page(self, index: int) -> None:
        if 0 <= index < self.tabs.count():
            self.tabs.removeTab(index)
            self._sync_tabs()

    def _close_current(self) -> None:
        if self.tabs.currentWidget() is self.pages["editor"] and self.documents.count():
            self._close_document(self.documents.currentIndex())
        else:
            self.close_page(self.tabs.currentIndex())

    def _sync_tabs(self) -> None:
        has_tabs = self.tabs.count() > 0
        self.stack.setCurrentIndex(0 if has_tabs else 1)
        self.close_action.setEnabled(has_tabs)

    def set_language(self, language: str) -> None:
        if language in _LANGUAGES and language != self.language:
            self.language = language
            self._translate()

    def set_mode(self, mode: str) -> None:
        if mode not in _MODES or mode == self.mode:
            return
        self.settings.setValue(f"docks/{self.mode}", self.saveState(_VERSION))
        self.mode = mode
        with QSignalBlocker(self.mode_picker):
            self.mode_picker.setCurrentIndex(_MODES.index(mode))
        self._restore_layout()
        self._show_diagnostic()

    def reset_layout(self) -> None:
        for key, (area, basic) in _PANELS.items():
            dock = self.docks[key]
            dock.setFloating(False)
            self.removeDockWidget(dock)
            self.addDockWidget(area, dock)
            dock.setVisible(basic or self.mode == "advanced")
        self.tabifyDockWidget(self.docks["runs"], self.docks["journal"])
        self.tabifyDockWidget(self.docks["runs"], self.docks["permissions"])
        self.tabifyDockWidget(self.docks["runs"], self.docks["errors"])
        self.tabifyDockWidget(self.docks["runs"], self.docks["performance"])
        if self.mode == "advanced":
            self.tabifyDockWidget(self.docks["target"], self.docks["debugger"])
            for key in ("profiler", "diagnostics"):
                self.tabifyDockWidget(self.docks["runs"], self.docks[key])
        self.docks["runs"].raise_()
        self.docks["target"].raise_()
        self.resizeDocks(
            [self.docks["project"], self.docks["target"]], [200, 220], Qt.Orientation.Horizontal
        )
        self.resizeDocks([self.docks["runs"]], [142], Qt.Orientation.Vertical)

    def _restore_layout(self) -> None:
        self.reset_layout()
        state = self.settings.value(f"docks/{self.mode}")
        if isinstance(state, QByteArray) and not self.restoreState(state, _VERSION):
            self.reset_layout()
        for key, (_, basic) in _PANELS.items():
            enabled = basic or self.mode == "advanced"
            action = self.docks[key].toggleViewAction()
            action.setVisible(enabled)
            if not enabled:
                self.docks[key].hide()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._can_close(tuple(self.open_documents)):
            event.ignore()
            return
        self.runtime.shutdown()
        self.errors.shutdown()
        self.performance.shutdown()
        self.tools.shutdown()
        for editor in tuple(self.open_documents):
            self._remove_document(editor)
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue(f"docks/{self.mode}", self.saveState(_VERSION))
        self.settings.setValue("mode", self.mode)
        self.settings.setValue("language", self.language)
        self.settings.setValue(
            "tabs",
            [
                page.objectName()
                for i in range(self.tabs.count())
                if (page := self.tabs.widget(i)) is not None
            ],
        )
        selected = self.tabs.currentWidget()
        self.settings.setValue("current_tab", selected.objectName() if selected is not None else "")
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(self, self.windowTitle(), self._text("saved_error"))
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    window = Workspace(QSettings("AutoPilotStudio", "Workspace"))
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
