"""BoardGuard Windows 自包含打包运行时路径、归档定位与内部验收子进程分发单元测试。"""

import importlib.util
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from boardguard.adapters.easyeda import build_verifier_command  # noqa: E402
from boardguard.core.paths import (  # noqa: E402
    INTERNAL_VERIFY_FLAG,
    get_default_archive_root,
    get_probe_script,
    get_resource_root,
    get_rules_dir,
    get_verifier_script,
    get_write_script,
)
from boardguard.desktop import app as desktop_app  # noqa: E402
import 运行变更实验  # noqa: E402


def _load_boardguard_entry_module():
    entry_path = REPO_ROOT / "packaging" / "windows" / "boardguard_entry.py"
    spec = importlib.util.spec_from_file_location("boardguard_windows_entry", entry_path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


class PackagingRuntimeUnitTests(unittest.TestCase):
    def test_source_mode_paths_and_verifier_command(self):
        with TemporaryDirectory(prefix="BoardGuard-pkg-src-") as tmp:
            tmp_dir = Path(tmp)
            self.assertEqual(get_resource_root(), REPO_ROOT.resolve())
            self.assertEqual(get_write_script(), REPO_ROOT.resolve() / "核心工具" / "修改原理图属性.js")
            self.assertEqual(get_probe_script(), REPO_ROOT.resolve() / "阶段零技术验证" / "实验脚本" / "读取嘉立创工程.js")
            self.assertEqual(get_rules_dir(), REPO_ROOT.resolve() / "核心工具" / "规则样例")
            self.assertEqual(get_default_archive_root(), REPO_ROOT.resolve() / "阶段零技术验证" / "运行归档")
            self.assertEqual(运行变更实验._resolve_lab_root(), REPO_ROOT.resolve() / "阶段零技术验证")

            cmd = build_verifier_command(
                "lceda-pro.exe",
                tmp_dir / "base",
                tmp_dir / "cand",
                tmp_dir / "rule.json",
                tmp_dir / "out",
            )
            self.assertEqual(cmd[0], sys.executable)
            self.assertEqual(cmd[1:4], ["-B", "-X", "utf8"])
            self.assertEqual(Path(cmd[4]), get_verifier_script())
            self.assertNotIn(INTERNAL_VERIFY_FLAG, cmd)

    def test_frozen_mode_paths_localappdata_and_internal_verifier_command(self):
        with TemporaryDirectory(prefix="BoardGuard-pkg-frozen 中文 空格-") as tmp:
            tmp_dir = Path(tmp)
            fake_meipass = tmp_dir / "BoardGuard 测试版" / "_internal"
            fake_meipass.mkdir(parents=True)
            fake_exe = tmp_dir / "BoardGuard 测试版" / "BoardGuard.exe"
            fake_localappdata = tmp_dir / "LocalAppData"

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(fake_meipass), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
            ):
                self.assertEqual(get_resource_root(), fake_meipass.resolve())
                self.assertEqual(get_write_script(), fake_meipass.resolve() / "核心工具" / "修改原理图属性.js")
                self.assertEqual(
                    get_probe_script(),
                    fake_meipass.resolve() / "阶段零技术验证" / "实验脚本" / "读取嘉立创工程.js",
                )
                self.assertEqual(get_rules_dir(), fake_meipass.resolve() / "核心工具" / "规则样例")
                self.assertEqual(运行变更实验._resolve_lab_root(), fake_meipass.resolve() / "阶段零技术验证")
                self.assertEqual(
                    get_default_archive_root(env={"LOCALAPPDATA": str(fake_localappdata)}),
                    fake_localappdata / "BoardGuard" / "运行归档",
                )

                cmd = build_verifier_command(
                    "D:\\EDA\\lceda-pro.EXE",
                    tmp_dir / "原工程",
                    tmp_dir / "改版工程",
                    tmp_dir / "规则.json",
                    tmp_dir / "输出目录",
                )
                self.assertEqual(cmd[0], str(fake_exe))
                self.assertEqual(cmd[1], INTERNAL_VERIFY_FLAG)
                self.assertNotIn("-B", cmd)
                self.assertNotIn("-X", cmd)
                self.assertIn("--baseline", cmd)
                self.assertIn("--candidate", cmd)
                self.assertIn("--contract", cmd)
                self.assertIn("--output", cmd)
                self.assertIn("--cli", cmd)

    def test_internal_verify_dispatch_propagates_exit_codes_without_gui(self):
        captured = []

        def _fake_verifier_main(args):
            captured.append(list(args))
            return 1

        boardguard_entry = _load_boardguard_entry_module()
        with (
            mock.patch("独立验收.main", side_effect=_fake_verifier_main),
            mock.patch.object(desktop_app.tk, "Tk", side_effect=AssertionError("不应初始化 Tk 窗口")),
        ):
            code_app = desktop_app.main([INTERNAL_VERIFY_FLAG, "--baseline", "a", "--candidate", "b"])
            code_entry = boardguard_entry.main([INTERNAL_VERIFY_FLAG, "--baseline", "c", "--candidate", "d"])

        self.assertEqual(code_app, 1)
        self.assertEqual(code_entry, 1)
        self.assertEqual(
            captured,
            [
                ["--baseline", "a", "--candidate", "b"],
                ["--baseline", "c", "--candidate", "d"],
            ],
        )

    def test_version_metadata_consistent_across_package_and_windows_build_scripts(self):
        import boardguard

        version = boardguard.__version__
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")

        portable_ps1 = (REPO_ROOT / "packaging" / "windows" / "build_portable.ps1").read_text(encoding="utf-8")
        setup_ps1 = (REPO_ROOT / "packaging" / "windows" / "build_setup.ps1").read_text(encoding="utf-8")
        iss_text = (REPO_ROOT / "packaging" / "windows" / "BoardGuard.iss").read_text(encoding="utf-8")

        m_portable = re.search(r'\[string\]\$AppVersion\s*=\s*"([^"]+)"', portable_ps1)
        m_setup = re.search(r'\[string\]\$AppVersion\s*=\s*"([^"]+)"', setup_ps1)
        m_iss = re.search(r'#define\s+AppVersion\s+"([^"]+)"', iss_text)

        self.assertIsNotNone(m_portable)
        self.assertIsNotNone(m_setup)
        self.assertIsNotNone(m_iss)
        self.assertEqual(m_portable.group(1), version)
        self.assertEqual(m_setup.group(1), version)
        self.assertEqual(m_iss.group(1), version)
        # 正式安装包必须始终保留生产 AppId，确保用户可平滑覆盖升级，并在覆盖升级时清理旧 _internal 残留。
        self.assertIn("AppId={{B8ADE93A-BEF8-49C1-A2C6-DE167A0044B1}", iss_text)
        self.assertIn("VersionInfoVersion={#AppVersion}.0", iss_text)
        self.assertIn('Type: filesandordirs; Name: "{app}\\_internal"', iss_text)


if __name__ == "__main__":
    unittest.main()
