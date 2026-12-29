"""Headless Qt 6 GUI smoke tests (runs automatically when PySide6 is available)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False

from appima.core.config import AppimaPaths
from appima.core.manager import AppManager


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 is not installed in this environment")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _make_manager(self, root: Path) -> AppManager:
        paths = AppimaPaths(
            config_dir=root / "config" / "appima",
            data_dir=root / "data" / "appima",
            cache_dir=root / "cache" / "appima",
            applications_dir=root / "data" / "applications",
            systemd_user_dir=root / "config" / "systemd" / "user",
        )
        mgr = AppManager(paths=paths, refresh_desktop=False)
        mgr.update_config(apps_dir=root / "Apps")
        return mgr

    def test_main_window_and_dialogs_open_cleanly(self) -> None:
        from appima.gui.add_dialog import AddAppDialog
        from appima.gui.details_dialog import AppDetailsDialog
        from appima.gui.main_window import AppRowWidget, MainWindow
        from appima.gui.settings_dialog import SettingsDialog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = self._make_manager(root)
            sample = root / "Sample-1.2.3.AppImage"
            sample.write_bytes(b"\x7fELF\x02\x01\x01" + b"\x00" * 57 + b"xyz" * 16)
            rec = mgr.install_app(str(sample))

            win = MainWindow(manager=mgr)
            # Update All button must be greyed out when no updates are available
            self.assertFalse(win.update_all_btn.isEnabled())
            self.assertEqual(win.update_all_btn.text(), "Update All")

            # When an update is available, Update All becomes enabled with count
            rec.available_version = "2.0.0"
            mgr.db.upsert_app(rec)
            win.refresh_apps()
            self.assertTrue(win.update_all_btn.isEnabled())
            self.assertEqual(win.update_all_btn.text(), "Update All (1)")

            # Clear available_version again -> disabled
            rec.available_version = ""
            mgr.db.upsert_app(rec)
            win.refresh_apps()
            self.assertFalse(win.update_all_btn.isEnabled())

            self.assertEqual(win.list_layout.count(), 2)  # 1 row + trailing stretch
            row = win.list_layout.itemAt(0).widget()
            self.assertIsInstance(row, AppRowWidget)

            # Verify Details dialog instantiates cleanly
            details = AppDetailsDialog(mgr, rec, parent=win)
            self.assertEqual(details.windowTitle(), rec.name)
            details.close()

            # Verify clicking the row's Details button actually triggers _open_details
            opened = []
            orig_exec = AppDetailsDialog.exec

            def _fake_exec(dlg: AppDetailsDialog) -> int:
                opened.append(dlg.record.id)
                return AppDetailsDialog.DialogCode.Rejected

            AppDetailsDialog.exec = _fake_exec  # type: ignore[method-assign]
            try:
                assert isinstance(row, AppRowWidget)
                row.details_btn.click()
                QTimer.singleShot(0, self._app.quit)
                self._app.exec()
            finally:
                AppDetailsDialog.exec = orig_exec  # type: ignore[method-assign]

            self.assertEqual(opened, [rec.id])

            # Verify Add, Settings, ResolveConflict, and UnmanagedDetails dialogs
            from appima import __version__
            from appima.gui.conflict_dialog import ResolveConflictDialog
            from appima.gui.main_window import UnmanagedRowWidget
            from appima.gui.unmanaged_dialog import UnmanagedDetailsDialog

            add_dlg = AddAppDialog(mgr, parent=win)
            self.assertEqual(add_dlg.wizard_btn.text(), "App Wizard…")

            # Verify AppWizardDialog opens cleanly and handles candidate action labels
            from appima.core.discovery import AppCandidate, DiscoveryResult
            from appima.gui.wizard_dialog import AppWizardDialog

            wiz_dlg = AppWizardDialog(mgr, parent=add_dlg, check_agy_on_open=False)
            wiz_dlg._on_search_done(
                DiscoveryResult(
                    query="sample",
                    candidates=[
                        AppCandidate(
                            source_kind="direct",
                            title="Sample (Developer Direct Download)",
                            app_name="Sample",
                            source="https://example.org/Sample.AppImage",
                            version="2.0.0",
                            verified=True,
                            via_agy=True,
                        ),
                        AppCandidate(
                            source_kind="arch",
                            title="sample (Arch extra)",
                            app_name="sample",
                            source="sample",
                            version="2.0.0-1",
                            verified=True,
                        ),
                    ],
                )
            )
            self.assertEqual(wiz_dlg.results_list.count(), 2)
            self.assertTrue(wiz_dlg.action_btn.isEnabled())
            self.assertEqual(wiz_dlg.action_btn.text(), "Use in Add App")
            wiz_dlg.results_list.setCurrentRow(1)
            self.assertEqual(
                wiz_dlg.action_btn.text(), "Install 'sample' via pacman…"
            )

            # Clicking pacman install closes AppWizardDialog cleanly when launched
            from unittest import mock

            with mock.patch(
                "appima.gui.wizard_dialog.launch_pacman_install_in_terminal",
                return_value=(True, "Opened konsole to run: sudo pacman -S sample"),
            ):
                wiz_dlg._on_action_clicked()
            self.assertEqual(
                wiz_dlg.result(), AppWizardDialog.DialogCode.Accepted
            )
            self.assertIn("sudo pacman -S sample", wiz_dlg.launched_terminal_install)
            add_dlg.close()
            settings_dlg = SettingsDialog(mgr, parent=win)
            self.assertIn(__version__, settings_dlg.version_label.text())
            settings_dlg.close()

            conflicts = mgr.find_conflicting_apps(rec.name)
            conflict_dlg = ResolveConflictDialog(
                mgr,
                candidate_name=rec.name,
                version="2.0.0",
                conflicts=conflicts,
                parent=win,
            )
            # Suggested unique name is valid
            self.assertTrue(conflict_dlg.continue_btn.isEnabled())
            # Typing the exact existing name disables Continue
            conflict_dlg.name_edit.setText(rec.name)
            self.assertFalse(conflict_dlg.continue_btn.isEnabled())
            # Typing a distinct name re-enables Continue
            conflict_dlg.name_edit.setText(f"{rec.name} 2.0")
            self.assertTrue(conflict_dlg.continue_btn.isEnabled())
            conflict_dlg.close()

            # Add an unmanaged AppImage in Apps folder and verify row + inspection dialog
            unmanaged_ai = root / "Apps" / "ExtraTool-1.0.AppImage"
            unmanaged_ai.write_bytes(b"\x7fELF\x02\x01\x01" + b"\x00" * 57 + b"abc" * 16)
            win.refresh_apps()
            widgets = [
                win.list_layout.itemAt(i).widget()
                for i in range(win.list_layout.count())
                if win.list_layout.itemAt(i).widget() is not None
            ]
            u_rows = [w for w in widgets if isinstance(w, UnmanagedRowWidget)]
            self.assertEqual(len(u_rows), 1)
            self.assertEqual(u_rows[0].delete_btn.text(), "Delete")
            preview = mgr.inspect_unmanaged(unmanaged_ai)
            u_dlg = UnmanagedDetailsDialog(preview, parent=win)
            self.assertIn(preview.name, u_dlg.windowTitle())
            u_dlg.close()
            win.close()


if __name__ == "__main__":
    unittest.main()
