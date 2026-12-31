"""Local PySide6 workspace shell. The headless API and CLI need no Qt imports."""

import sys
from functools import partial
from typing import Final

from PySide6.QtCore import QByteArray, QSettings, QSignalBlocker, Qt
from PySide6.QtGui import QAction, QCloseEvent, QFontDatabase, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDockWidget,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

_AREA = Qt.DockWidgetArea
_VERSION: Final = 1
_MODES = ("basic", "advanced")
_LANGUAGES = ("ru", "en")
_PANELS = {
    "project": (_AREA.LeftDockWidgetArea, True),
    "target": (_AREA.RightDockWidgetArea, True),
    "runs": (_AREA.BottomDockWidgetArea, True),
    "journal": (_AREA.BottomDockWidgetArea, True),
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
    "project": ("Проект", "Project"),
    "target": ("Целевое окно", "Target window"),
    "runs": ("Экземпляры", "Instances"),
    "journal": ("Журнал", "Journal"),
    "debugger": ("Отладчик", "Debugger"),
    "profiler": ("Профилировщик", "Profiler"),
    "diagnostics": ("Диагностика", "Diagnostics"),
    "project_body": ("Проект не открыт", "No project open"),
    "target_body": ("Окно не выбрано", "No window selected"),
    "runs_body": ("Нет активных запусков", "No active runs"),
    "journal_body": ("Журнал пуст", "No journal entries"),
    "debugger_body": ("Нет сеанса отладки", "No debugging session"),
    "profiler_body": ("Нет данных профилирования", "No profiling data"),
    "diagnostics_body": ("Нет диагностических сообщений", "No diagnostics"),
    "editor_body": ("Пример Python · только чтение", "Python sample · read only"),
    "tools_body": (
        "Захват, поиск и OCR доступны через CLI autopilot.",
        "Capture, vision, and OCR are available through the autopilot CLI.",
    ),
    "help_body": (
        "Откройте меню «Вид», чтобы вернуть вкладку или панель. "
        "Офлайн-справка по Python API доступна через autopilot help.",
        "Use the View menu to reopen a tab or panel. "
        "Run autopilot help for the offline Python API reference.",
    ),
    "no_tabs": ("Нет открытых вкладок", "No open tabs"),
    "open_editor": ("Открыть редактор", "Open editor"),
}
_SAMPLE = (
    "from decimal import Decimal\n\n"
    "from autopilot_studio.api import parse_number\n\n\n"
    'reading = parse_number("25%", "en-US")\n'
    "print(reading.value * Decimal(100))\n"
)


class Workspace(QMainWindow):
    """Two independent dock arrangements with shared tabs and language."""

    def __init__(self, settings: QSettings) -> None:
        super().__init__()
        self.settings = settings
        self.mode = self._choice("mode", _MODES)
        self.language = self._choice("language", _LANGUAGES)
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
        self._build_navigation()

        for key in _PAGES:
            page = QWidget()
            page.setObjectName(key)
            layout = QVBoxLayout(page)
            layout.setContentsMargins(18, 18, 18, 18)
            self.page_labels[key] = self._label(layout)
            if key == "editor":
                self.editor = QPlainTextEdit(_SAMPLE)
                self.editor.setReadOnly(True)
                fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
                if self.font().pointSizeF() > fixed.pointSizeF():
                    fixed.setPointSizeF(self.font().pointSizeF())
                self.editor.setFont(fixed)
                layout.addWidget(self.editor)
            else:
                layout.addStretch()
            self.pages[key] = page
        for key in _PANELS:
            dock = QDockWidget(self)
            dock.setObjectName(f"panel.{key}")
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.setContentsMargins(14, 14, 14, 14)
            self.dock_labels[key] = self._label(layout)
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

    def _choice(self, key: str, values: tuple[str, ...]) -> str:
        value = self.settings.value(key)
        return value if isinstance(value, str) and value in values else values[0]

    @staticmethod
    def _label(layout: QVBoxLayout) -> QLabel:
        label = QLabel()
        label.setWordWrap(True)
        layout.addWidget(label)
        return label

    def _build_navigation(self) -> None:
        self.file_menu = self.menuBar().addMenu("")
        self.exit_action = self.file_menu.addAction("", self.close)
        self.exit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.view_menu = self.menuBar().addMenu("")
        self.pages_menu = self.view_menu.addMenu("")
        for key in _PAGES:
            self.page_actions[key] = self.pages_menu.addAction("", partial(self.open_page, key))
        self.page_actions["help"].setShortcut(QKeySequence.StandardKey.HelpContents)
        self.close_action = QAction(self)
        self.close_action.setShortcut(QKeySequence.StandardKey.Close)
        self.close_action.triggered.connect(lambda: self.close_page(self.tabs.currentIndex()))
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
        self.reset_action.setText(self._text("reset"))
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
            self.dock_labels[key].setText(self._text(f"{key}_body"))
        for key, page in self.pages.items():
            self.page_labels[key].setText(self._text(f"{key}_body"))
            self.page_actions[key].setText(self._text(key))
            index = self.tabs.indexOf(page)
            if index >= 0:
                self.tabs.setTabText(index, self._text(key))
        self.editor.setAccessibleName(self._text("editor_body"))

    def open_page(self, key: str) -> None:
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

    def reset_layout(self) -> None:
        for key, (area, basic) in _PANELS.items():
            dock = self.docks[key]
            dock.setFloating(False)
            self.removeDockWidget(dock)
            self.addDockWidget(area, dock)
            dock.setVisible(basic or self.mode == "advanced")
        self.tabifyDockWidget(self.docks["runs"], self.docks["journal"])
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
