import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

try:
    from PySide6.QtCore import QByteArray, QSettings, Qt
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio.gui import Workspace


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "layout.ini"

    def open(self):
        window = Workspace(QSettings(str(self.path), QSettings.Format.IniFormat))
        window.show()
        self.app.processEvents()
        self.addCleanup(window.close)
        return window

    def test_modes_keep_independent_dock_layouts_and_language(self):
        window = self.open()
        self.assertEqual(window.docks["project"].windowTitle(), "Проект")
        self.assertTrue(window.docks["debugger"].isHidden())
        window.docks["project"].close()
        window.set_mode("advanced")
        self.assertFalse(window.docks["debugger"].isHidden())
        window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, window.docks["project"])
        window.set_language("en")
        window.set_mode("basic")
        self.assertTrue(window.docks["project"].isHidden())
        window.close()

        reopened = self.open()
        self.assertEqual(reopened.docks["project"].windowTitle(), "Project")
        self.assertTrue(reopened.docks["project"].isHidden())
        reopened.set_mode("advanced")
        self.assertEqual(
            reopened.dockWidgetArea(reopened.docks["project"]),
            Qt.DockWidgetArea.RightDockWidgetArea,
        )

    def test_tab_order_selection_and_reopening(self):
        window = self.open()
        window.open_page("help")
        window.open_page("tools")
        window.tabs.tabBar().moveTab(2, 0)
        window.close_page(window.tabs.indexOf(window.pages["editor"]))
        window.open_page("help")
        window.close()

        reopened = self.open()
        self.assertEqual(
            [reopened.tabs.widget(i).objectName() for i in range(reopened.tabs.count())],
            ["tools", "help"],
        )
        self.assertEqual(reopened.tabs.currentWidget().objectName(), "help")
        reopened.open_page("editor")
        reopened.open_page("editor")
        self.assertEqual(reopened.tabs.count(), 3)

    def test_bad_layout_restores_defaults_and_all_tabs_can_be_closed(self):
        settings = QSettings(str(self.path), QSettings.Format.IniFormat)
        settings.setValue("language", "unknown")
        settings.setValue("mode", "unknown")
        settings.setValue("docks/basic", QByteArray(b"broken"))
        settings.setValue("tabs", ["unknown", "editor", "editor"])
        settings.sync()
        window = self.open()
        self.assertEqual(window.tabs.count(), 1)
        self.assertFalse(window.docks["project"].isHidden())
        self.assertEqual(window.docks["project"].windowTitle(), "Проект")
        window.close_action.trigger()
        self.assertEqual(window.tabs.count(), 0)
        self.assertTrue(window.empty_button.isVisible())
        window.empty_button.click()
        self.assertEqual(window.tabs.count(), 1)
        window.set_language("en")
        self.assertEqual(window.tabs.tabText(0), "Editor")
        window.docks["project"].toggleViewAction().trigger()
        self.assertTrue(window.docks["project"].isHidden())
        window.reset_action.trigger()
        self.assertFalse(window.docks["project"].isHidden())

    def test_navigation_controls_fit_at_current_dpi_in_both_languages(self):
        window = self.open()
        for language in ("ru", "en"):
            window.set_language(language)
            for mode in ("basic", "advanced"):
                window.set_mode(mode)
                self.app.processEvents()
                for widget in (
                    window.mode_picker,
                    window.language_picker,
                    window.mode_label,
                    window.language_label,
                ):
                    self.assertTrue(widget.isVisible())
                    self.assertGreaterEqual(widget.width(), widget.sizeHint().width())
                    self.assertGreaterEqual(widget.height(), widget.sizeHint().height())
        expected = os.getenv("GUI01_DEVICE_SCALE")
        if expected is not None:
            self.assertAlmostEqual(window.devicePixelRatio(), float(expected), places=2)

    def test_geometry_persists_and_failed_save_allows_exit(self):
        window = self.open()
        available = window.screen().availableGeometry()
        width, height = min(980, available.width() - 80), min(650, available.height() - 80)
        window.move(available.left() + 24, available.top() + 24)
        window.resize(width, height)
        window.close()
        reopened = self.open()
        self.assertEqual((reopened.width(), reopened.height()), (width, height))
        with (
            patch.object(reopened.settings, "status", return_value=QSettings.Status.AccessError),
            patch("autopilot_studio.gui.QMessageBox.warning") as warning,
        ):
            self.assertTrue(reopened.close())
            warning.assert_called_once()
