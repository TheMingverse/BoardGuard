import json
import sys
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from boardguard.adapters.deepseek import DeepSeekClient, resolve_deepseek_api_key
from boardguard.adapters.windows_credentials import WindowsCredentialStore
from boardguard.core.errors import BoardGuardError
from boardguard.desktop.app import BoardGuardDesktopApp


class ModelSettingsTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 凭据管理器")
    def test_windows_credential_storage_roundtrip(self):
        target = f"BoardGuard/Tests/{uuid4()}"
        store = WindowsCredentialStore(target)
        try:
            self.assertIsNone(store.load())
            store.save("test-placeholder-1")
            self.assertEqual(WindowsCredentialStore(target).load(), "test-placeholder-1")
            store.save("test-placeholder-2")
            self.assertEqual(WindowsCredentialStore(target).load(), "test-placeholder-2")
        finally:
            store.clear()
        self.assertIsNone(WindowsCredentialStore(target).load())

    def test_credential_priority_and_fixed_connection_probe(self):
        env = {"DEEPSEEK_API_KEY": "test-environment-key"}
        self.assertEqual(resolve_deepseek_api_key("test-input-key", env, saved_key="test-saved-key")[0], "test-input-key")
        self.assertEqual(
            resolve_deepseek_api_key(None, env, saved_key="test-saved-key"),
            ("test-saved-key", "windows_credential_manager"),
        )
        client = DeepSeekClient("test-placeholder")
        with patch("boardguard.adapters.deepseek.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": "OK"}}]},
            ).encode()
            client.test_connection()
            request = send.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer test-placeholder")
            payload = json.loads(request.data)
            self.assertEqual(payload["messages"], [{"role": "user", "content": "只回复 OK。"}])
            self.assertEqual(payload["model"], client.model)
            self.assertNotIn("tools", payload)
            self.assertNotIn("tool_choice", payload)

    def test_desktop_saves_reuses_and_removes_key_with_no_engineering_task(self):
        store = MagicMock()
        store.load.return_value = None
        root = tk.Tk()
        root.withdraw()
        try:
            app = BoardGuardDesktopApp(root, env={}, credential_store=store)
            self.assertFalse(app.start_connection_test())
            self.assertIn("填入密钥", app.model_status_var.get())
            app.api_key_var.set("test-placeholder")
            self.assertTrue(app.save_model_settings())
            store.save.assert_called_once_with("test-placeholder")
            self.assertEqual(app.api_key_var.get(), "")
            self.assertIn("已保存密钥", app.model_status_var.get())
        finally:
            root.destroy()

        store.load.return_value = "test-placeholder"
        root = tk.Tk()
        root.withdraw()
        try:
            planner = MagicMock(return_value={"status": "NEEDS_CLARIFICATION", "clarification": "测试结束"})
            app = BoardGuardDesktopApp(
                root, initial_project="demo.eprj3", initial_task="查询 C2",
                env={}, credential_store=store, planner_fn=planner,
            )
            with patch("boardguard.desktop.app.DeepSeekClient") as client:
                self.assertTrue(app.start_connection_test())
                self.assertFalse(app.start_connection_test())
                self.assertFalse(app.start_planning())
                self._wait_for_idle(root, lambda: app._connection_testing)
                client.assert_called_once_with("test-placeholder")
                self.assertIn("连接成功", app.model_status_var.get())

                client.return_value.test_connection.side_effect = BoardGuardError(
                    "MODEL_AUTH_FAILED", "external response containing test-placeholder"
                )
                self.assertTrue(app.start_connection_test())
                self._wait_for_idle(root, lambda: app._connection_testing)
                self.assertIn("密钥验证失败", app.model_status_var.get())
                self.assertNotIn("test-placeholder", app.model_status_var.get())
            self.assertEqual(app._current_task_dir, "")
            self.assertTrue(app.start_planning())
            self._wait_for_idle(root, lambda: app._running)
            planner.assert_called_once()
            self.assertEqual(planner.call_args.kwargs["saved_api_key"], "test-placeholder")
            self.assertEqual(planner.call_args.kwargs["api_key"], "")
            self.assertTrue(app.clear_saved_model_key())
            store.clear.assert_called_once_with()
            self.assertFalse(app.start_connection_test())
        finally:
            root.destroy()

    def _wait_for_idle(self, root, is_busy):
        deadline = time.monotonic() + 2
        while is_busy() and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        self.assertFalse(is_busy())
