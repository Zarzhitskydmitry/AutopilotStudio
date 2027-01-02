import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_plugin_manager import fixture

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QSettings, QThreadPool
    from PySide6.QtWidgets import QApplication

    from autopilot_studio.gui import Workspace
    from autopilot_studio.plugin_manager import PluginManager
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "requires Qt")
class PluginDialogTests(unittest.TestCase):
    def test_workspace_installs_toggles_and_removes_with_help(self):
        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = QSettings(str(root / "layout.ini"), QSettings.Format.IniFormat)
            with patch(
                "autopilot_studio.gui.PluginManager", return_value=PluginManager(root / "db")
            ):
                workspace = Workspace(settings)
            try:
                with patch.object(workspace, "_confirm", return_value=True) as confirm:
                    workspace.plugin_action.trigger()
                    dialog = workspace.plugin_dialog
                    self.assertIsNotNone(dialog)
                    dialog.review(fixture(root / "plugin"))

                    def complete():
                        for _ in range(3):
                            self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
                            app.processEvents()
                        self.assertFalse(dialog.busy)

                    complete()
                    self.assertEqual(dialog.entries.count(), 1)
                    self.assertIn("SHA-256", confirm.call_args.args[0])
                    self.assertFalse(dialog.buttons["run"].isEnabled())
                    self.assertTrue(dialog.buttons["enable"].isEnabled())
                    self.assertTrue(
                        any(
                            key == "fixture.plugin.describe"
                            for key, _ in workspace.help_panel.installed_documents
                        )
                    )
                    dialog.buttons["enable"].click()
                    complete()
                    self.assertTrue(dialog.buttons["run"].isEnabled())
                    dialog.buttons["disable"].click()
                    complete()
                    self.assertFalse(dialog.buttons["run"].isEnabled())
                    dialog.buttons["remove"].click()
                    complete()
                    self.assertEqual(dialog.entries.count(), 0)
                    self.assertEqual(workspace.help_panel.installed_documents, ())
                    confirm.reset_mock()
                    dialog.review(fixture(root / "plugin"))
                    dialog.close()
                    complete()
                    confirm.assert_not_called()
                    self.assertEqual(workspace.plugin_manager.installed(), {})
            finally:
                if workspace.plugin_dialog is not None:
                    workspace.plugin_dialog.close()
                workspace.close()
