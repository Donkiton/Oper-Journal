from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel

import modern_app
from modern_app import (
    JournalWindow, ProgramInstanceLock, ValidationErrorDialog,
    establish_startup_database, open_database_root,
)


class InstanceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / ".journal.lock"
        self.holder = ProgramInstanceLock(self.path)
        self.addCleanup(self.holder.release)
        self.second = ProgramInstanceLock(self.path)
        self.addCleanup(self.second.release)
        self.store = Mock(database_root=self.root)

    def acquire(self) -> None:
        with (
            patch("modern_app.socket.gethostname", return_value="PC-TEST"),
            patch("modern_app.os.getlogin", return_value="Иванова"),
            patch.dict(os.environ, USERDOMAIN="TEST"),
            patch("modern_app.PROCESS_STARTED_LOCAL", datetime.fromisoformat("2026-10-24T08:15:12+10:00")),
        ):
            self.assertTrue(self.holder.acquire())

    def test_startup_and_switch_show_the_same_holder_without_connecting(self) -> None:
        self.acquire()
        with patch("modern_app.ValidationErrorDialog") as dialog:
            self.assertEqual(establish_startup_database(self.store, Mock()), (None, None))
        title, message, parent = dialog.call_args.args
        self.assertEqual(title, "Программа уже открыта")
        self.assertIsNone(parent)
        self.assertIn("Компьютер: PC-TEST", message)
        self.assertIn("Пользователь: TEST\\Иванова", message)
        self.assertIn("Время запуска: 24.10.2026 08:15", message)
        self.store.connect.assert_not_called()

        window = Mock()
        window.path_field.text.return_value = str(self.root)
        window.store.database_root = self.root / "current"
        JournalWindow.save_database_root(window)
        window.show_validation_error.assert_called_once_with("Журнал уже открыт", message)
        window.store.connect.assert_not_called()
        window.instance_lock.release.assert_not_called()

    def test_old_client_does_not_expose_stale_metadata(self) -> None:
        self.acquire()
        # После сбоя остаётся файл с корректными данными без активных замков.
        with patch("modern_app._delete_file", return_value=False):
            self.holder.release()
        self.assertTrue(self.path.exists())
        with patch("modern_app._publish_lock_owner", return_value=None):  # Поведение 1.0.9.
            self.acquire()
        lock, status, message = open_database_root(self.store, self.root, False)
        self.assertIsNone(lock)
        self.assertEqual(status, "locked")
        self.assertIn("на другом компьютере", message)
        self.assertNotIn("PC-TEST", message)

    def test_handoff_before_close_when_delete_is_denied(self) -> None:
        self.acquire()
        close = modern_app._close_handle
        acquired = []

        def acquire_before_close(handle: int) -> None:
            try:
                if handle == self.holder.handle:
                    acquired.append(self.second.acquire())
            finally:
                close(handle)

        with (
            patch("modern_app._delete_file", return_value=False),
            patch("modern_app._close_handle", side_effect=acquire_before_close),
            patch("modern_app.socket.gethostname", return_value="NEW-PC"),
        ):
            self.holder.release()
        self.assertEqual(acquired, [True])
        _, status, message = open_database_root(self.store, self.root, False)
        self.assertEqual(status, "locked")
        self.assertIn("NEW-PC", message)
        self.assertNotIn("PC-TEST", message)

    def test_stale_file_is_replaced_and_release_allows_next_launch(self) -> None:
        self.path.write_bytes(b"old" * 1000)
        self.acquire()
        self.assertFalse(self.second.acquire())
        self.assertEqual(self.second.error_code, 33)
        self.assertIn("PC-TEST", self.second.owner_details)
        self.holder.release()
        self.assertFalse(self.path.exists())
        self.assertTrue(self.second.acquire())
        self.assertEqual(self.second.owner_details, "")

    def test_write_or_identity_failure_does_not_disable_exclusion(self) -> None:
        for failure in (
            patch("modern_app._write_file", return_value=False),
            patch("modern_app.os.getlogin", side_effect=OSError),
        ):
            with self.subTest(failure=failure.attribute), failure:
                self.assertTrue(self.holder.acquire())
                self.assertFalse(self.second.acquire())
                self.assertEqual(self.second.error_code, 33)
                self.assertEqual(self.second.owner_details, "")
                self.holder.release()

    def test_malformed_owner_is_ignored(self) -> None:
        for data in (b"{", b"\xff", b"[]", b'{"computer":123,"user":"x"}', b"x" * 2049):
            with self.subTest(data=data[:16]), patch("modern_app._lock_owner_data", return_value=data):
                self.acquire()
                self.assertFalse(self.second.acquire())
                self.assertEqual(self.second.conflict_message("fallback"), "fallback")
                self.holder.release()

    def test_missing_folder_is_not_a_lock_conflict(self) -> None:
        lock = ProgramInstanceLock(self.root / "missing" / ".journal.lock")
        self.assertFalse(lock.acquire())
        self.assertNotEqual(lock.error_code, 33)
        self.assertFalse(lock.owner_details)

    def test_long_account_fits_in_dialog_as_plain_text(self) -> None:
        app = QApplication.instance() or QApplication([])
        with patch("modern_app.os.getlogin", return_value="W" * 100):
            self.assertTrue(self.holder.acquire())
        self.assertFalse(self.second.acquire())
        message = self.second.conflict_message("")
        self.assertIn("W" * 100, message.replace("\u200b", ""))
        dialog = ValidationErrorDialog("Программа уже открыта", message, None)
        self.addCleanup(dialog.close)
        dialog.show()
        app.processEvents()
        details = dialog.findChild(QLabel, "muted")
        self.assertGreaterEqual(details.width(), details.minimumSizeHint().width())
        self.assertGreaterEqual(details.height(), details.heightForWidth(details.width()))
