import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

try:
    from PySide6.QtCore import QSettings, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio._gui_runtime import _Poll
from autopilot_studio._permissions import TrustMode
from autopilot_studio.dispatcher import RuntimeClient, serve
from autopilot_studio.gui import Workspace


class GuiPermissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.window = Workspace(
            QSettings(str(self.root / "layout.ini"), QSettings.Format.IniFormat),
            namespace=f"sec03-{uuid4().hex[:12]}",
        )
        self.addCleanup(self.window.close)
        self.window.show()
        self.path = self.root / "script.py"
        self.path.write_text("pass\n", encoding="utf-8")
        self.window.open_file(self.path)
        self.panel = self.window.permissions
        self.window.runtime.buttons["permissions"].click()
        self.app.processEvents()

    def select_mode(self, mode):
        self.panel.profile.setCurrentIndex(self.panel.profile.findData(mode.value))

    def test_exact_scope_confirmation_and_reset_when_script_changes(self):
        self.assertTrue(self.window.docks["permissions"].isVisible())
        self.select_mode(TrustMode.RESTRICTED)
        self.panel.data.setChecked(True)
        self.panel.namespaces.setText("alpha, beta")
        self.panel.rights["write"].setChecked(True)
        self.panel.capture.setChecked(True)
        self.panel.title.setText("Fixture <window>")
        self.panel.region.setText("1,2,30,40")
        self.panel.ttl.setValue(30)
        with (
            patch.object(self.window.runtime, "submit") as submit,
            patch(
                "autopilot_studio.gui.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as confirmation,
        ):
            self.window.launch()
            submit.assert_not_called()
            self.assertIn("Fixture &lt;window&gt;", confirmation.call_args.args[2])
            self.assertEqual(confirmation.call_args.args[-1], QMessageBox.StandardButton.No)
            confirmation.return_value = QMessageBox.StandardButton.Yes
            self.window.launch()
            args = submit.call_args.args[1]
            self.assertEqual(args["trust_mode"], "restricted")
            self.assertFalse(args["trusted"])
            self.assertFalse(args["capture_output"])
            self.assertEqual(args["grant_ttl"], 30)
            self.assertEqual(
                args["grants"], {"alpha": ["read", "write"], "beta": ["read", "write"]}
            )
            self.assertEqual(args["desktop"]["regions"], {"Fixture <window>": [1, 2, 30, 40]})
            submit.reset_mock()
            self.panel.namespaces.setText("alpha, alpha")
            self.window.launch()
            submit.assert_not_called()
            self.assertIn("Проверьте пространства", self.window.statusBar().currentMessage())
        second = self.root / "another.py"
        second.write_text("pass\n", encoding="utf-8")
        self.window.open_file(second)
        self.assertFalse(self.panel.data.isChecked())
        self.assertFalse(self.panel.capture.isChecked())
        self.assertEqual(self.panel.ttl.value(), 0)
        self.window.set_language("en")
        self.assertEqual(self.window.docks["permissions"].windowTitle(), "Permissions")
        self.assertIn("Plugin permissions", self.panel.availability.text())

    def test_permission_audit_notifies_once_and_revokes_selected_instance(self):
        runtime = self.window.runtime
        identity = str(uuid4())
        runtime.states = {}
        states = [{"instance_id": identity, "state": "running"}]
        runtime._apply_poll(_Poll("server", states, {}, "", {}, []))
        event = {"event": "denied", "operation": "project", "at": time.monotonic()}
        active = {
            "instance_id": identity,
            "mode": "user",
            "state": "active",
            "seconds_remaining": 9,
            "namespaces": {"fixture": ["read"]},
            "desktop": {},
            "audit": [event],
        }
        notices = []
        self.panel.notify.connect(notices.append)
        snapshot = _Poll("server", states, {}, identity, {}, [], active)
        runtime._apply_poll(snapshot)
        runtime._apply_poll(snapshot)
        self.assertEqual(len(notices), 1)
        self.assertIn("Отказ в доступе", notices[0])
        self.assertIn("fixture", self.panel.current_grants.text())
        self.assertIn("Отказано", self.panel.audit.toPlainText())
        with (
            patch.object(runtime, "submit") as submit,
            patch.object(self.window, "_confirm") as confirm,
        ):
            confirm.return_value = False
            self.panel.revoke.click()
            submit.assert_not_called()
            confirm.return_value = True
            self.panel.revoke.click()
            submit.assert_called_once_with("revoke-permissions", {"instance_id": identity})
        expired = {**active, "state": "expired", "seconds_remaining": 0}
        expired["audit"] = [event, {"event": "expired", "operation": "run", "at": time.monotonic()}]
        runtime._apply_poll(_Poll("server", states, {}, identity, {}, [], expired))
        self.assertFalse(self.panel.revoke.isEnabled())
        self.assertIn("истёк", notices[-1])
        runtime._receive("poll", "", OSError())
        self.assertFalse(self.panel.revoke.isEnabled())
        self.assertFalse(self.panel.audit.toPlainText())

    def eventually(self, condition, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents()
            if value := condition():
                return value
            time.sleep(0.02)
        self.fail(f"Timed out: {self.window.runtime.notice.text()}")

    def confirm_next(self):
        handled = []

        def answer():
            modal = self.app.activeModalWidget()
            if isinstance(modal, QMessageBox):
                handled.append(modal.text())
                modal.button(QMessageBox.StandardButton.Yes).click()

        timer = QTimer(self.window)
        timer.setInterval(15)
        timer.timeout.connect(answer)
        timer.start()
        self.addCleanup(timer.stop)
        return timer, handled

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("SEC03_LIVE") == "1", "requires live Windows IPC and Qt"
    )
    def test_live_gui_denial_confirmed_temporary_grant_expiry_and_revoke(self):
        self.window.documents.currentWidget().setPlainText(
            """
from autopilot_studio.api import ProjectChannel, RunError, sleep

data = ProjectChannel("fixture")
for _ in range(300):
    try:
        if data.read("key") is None:
            data.compare_exchange("key", None, "synthetic")
        if data.read("key").value != "synthetic":
            raise AssertionError("Unexpected value")
    except RunError as error:
        if error.code != "access_denied":
            raise
    sleep(0.12)
"""
        )
        self.select_mode(TrustMode.USER)
        runtime = self.window.runtime
        shutdown = Event()
        server = Thread(
            target=serve, args=(runtime.namespace,), kwargs={"shutdown": shutdown}, daemon=True
        )
        server.start()

        def close_server():
            shutdown.set()
            server.join(timeout=12)
            self.assertFalse(server.is_alive())

        self.addCleanup(close_server)

        def connect():
            try:
                with RuntimeClient(namespace=runtime.namespace, autostart=False) as client:
                    return client.call("snapshot")
            except FileNotFoundError:
                return None

        def launch():
            timer, confirmed = self.confirm_next()
            try:
                runtime.buttons["launch"].click()
            finally:
                timer.stop()
            self.assertEqual(len(confirmed), 1)
            self.assertIn("Пользовательский", confirmed[0])

        notices = []
        self.panel.notify.connect(notices.append)
        self.eventually(connect)
        launch()
        self.eventually(lambda: "Отказано" in self.panel.audit.toPlainText())
        first = runtime.selected_id()
        self.assertTrue(first)
        self.assertIn("настройте грант", notices[-1])

        self.panel.data.setChecked(True)
        self.panel.namespaces.setText("fixture")
        self.panel.rights["write"].setChecked(True)
        self.panel.ttl.setValue(6)
        launch()
        self.eventually(
            lambda: runtime.selected_id() != first and "Разрешено" in self.panel.audit.toPlainText()
        )
        second = runtime.selected_id()
        self.eventually(lambda: self.panel.status.get("state") == "expired")
        self.assertIn("истёк", "\n".join(notices))
        self.assertIn("Истекли", self.panel.audit.toPlainText())

        self.panel.ttl.setValue(0)
        launch()
        self.eventually(
            lambda: (
                runtime.selected_id() != second and "Разрешено" in self.panel.audit.toPlainText()
            )
        )
        timer, confirmed = self.confirm_next()
        try:
            self.panel.revoke.click()
        finally:
            timer.stop()
        self.assertEqual(len(confirmed), 1)
        self.eventually(
            lambda: (
                self.panel.status.get("state") == "revoked"
                and "Отказано" in self.panel.audit.toPlainText()
            )
        )
        self.assertIn("отозваны", "\n".join(notices))
