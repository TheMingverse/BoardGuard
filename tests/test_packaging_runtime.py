"""BoardGuard Windows 自包含打包运行时路径、归档定位、内部验收子进程分发与安装安全回归测试。"""

import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
if sys.platform == "win32":
    import winreg
else:
    winreg = None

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

PRODUCTION_APP_ID = "{B8ADE93A-BEF8-49C1-A2C6-DE167A0044B1}"
UNITTEST_ISOLATED_APP_ID = "{E2B6F810-4D39-4C7A-8B1E-9A74C5201D33}"
UNITTEST_ISOLATED_APP_NAME = "BoardGuard 单元测试隔离验证"
KNOWN_OBSOLETE_INTERNAL_DLL_SHA256 = {
    "api-ms-win-core-fibers-l1-1-1.dll": "5ef70308bcca628ce6b0e2856b15b1c7ae340c3f9bbbc4c1071d8c191a34a5c3",
    "api-ms-win-core-kernel32-legacy-l1-1-1.dll": "5200b16cb2ddc61cfc07373a9a84aa85a3ab50806ca96c879c883275832944c1",
    "api-ms-win-core-sysinfo-l1-2-0.dll": "8a0900788859d0eb51c2f48f50cc6ed376a120b518100fa20e11d7702ccde260",
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _find_local_iscc() -> Path | None:
    cached = REPO_ROOT / "阶段零技术验证" / "运行缓存" / "windows-installer" / "Inno Setup 7" / "ISCC.exe"
    if cached.is_file():
        return cached
    return None


def _read_hkcu_uninstall_snapshot(app_id: str) -> dict | None:
    if winreg is None:
        return None
    subkey = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{app_id}_is1"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            values = {}
            idx = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, idx)
                    idx += 1
                    values[name] = val
                except OSError:
                    break
            return values
    except FileNotFoundError:
        return None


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
        # 正式安装包必须始终保留生产 AppId 与版本资源，且允许隔离测试覆盖 AppId 而不改动安全逻辑。
        self.assertIn(f'#define AppIdValue "{PRODUCTION_APP_ID}"', iss_text)
        self.assertIn("AppId={{#AppIdValue}", iss_text)
        self.assertIn("VersionInfoVersion={#AppVersion}.0", iss_text)

    def test_installer_script_disallows_unconditional_recursive_delete_and_pins_obsolete_hashes(self):
        iss_text = (REPO_ROOT / "packaging" / "windows" / "BoardGuard.iss").read_text(encoding="utf-8-sig")
        lower_text = iss_text.lower()

        # 严禁任何形式的无条件递归清理或目录级删除指令。
        self.assertNotIn("[installdelete]", lower_text)
        self.assertNotIn("filesandordirs", lower_text)
        self.assertNotIn("deltree(", lower_text)
        self.assertNotIn("remove-item", lower_text)
        self.assertNotIn("rmdir", lower_text)
        self.assertNotRegex(iss_text, r"DeleteFile\s*\([^)]*[\*\?]")

        # 必须具备交互与安装前双卡点，且废弃组件清理只能发生在安装完成后的 ssPostInstall。
        self.assertIn("function NextButtonClick(CurPageID: Integer): Boolean;", iss_text)
        self.assertIn("function PrepareToInstall(var NeedsRestart: Boolean): String;", iss_text)
        self.assertIn("if CurStep = ssPostInstall then", iss_text)
        self.assertIn("GetSHA256OfFile", iss_text)
        self.assertIn("GetFinalPathNameByHandleW", iss_text)
        self.assertIn("BG_FILE_ATTRIBUTE_REPARSE_POINT", iss_text)

        # 废弃清理清单必须精确绑定到已核实的 3 个旧版 ApiSet DLL 与其 64 位 SHA-256 指纹。
        cleaned_pairs = re.findall(
            r"SafeDeleteObsoleteInternalFile\s*\(\s*InternalDir\s*,\s*InternalFinalDir\s*,\s*'([^']+)'\s*,\s*'([0-9a-f]{64})'\s*\)",
            iss_text,
            flags=re.IGNORECASE,
        )
        self.assertEqual(
            {name.lower(): digest.lower() for name, digest in cleaned_pairs},
            KNOWN_OBSOLETE_INTERNAL_DLL_SHA256,
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows installer security behavior test requires Windows")
    def test_installer_security_behavior_with_isolated_test_appid(self):
        iscc = _find_local_iscc()
        if iscc is None:
            self.skipTest("本机未检测到 Inno Setup 7 编译器，跳过安装器实机行为测试")

        iss_path = REPO_ROOT / "packaging" / "windows" / "BoardGuard.iss"
        prod_reg_before = _read_hkcu_uninstall_snapshot(PRODUCTION_APP_ID)
        start_menu_dir = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs"
        test_start_lnk = start_menu_dir / f"{UNITTEST_ISOLATED_APP_NAME}.lnk"
        self.assertNotEqual(UNITTEST_ISOLATED_APP_ID, PRODUCTION_APP_ID)

        with TemporaryDirectory(prefix="BoardGuard-iss-sec-") as tmp:
            root = Path(tmp)
            payload_dir = root / "mini_payload"
            (payload_dir / "_internal" / "核心工具").mkdir(parents=True)
            # 构造最小合法 MZ PE 头与 BoardGuard 专有随包标记文件，用于验证安装器真实行为。
            (payload_dir / "BoardGuard.exe").write_bytes(b"MZ" + b"\x00" * 126 + b"BG_MINI_PAYLOAD_V012")
            (payload_dir / "_internal" / "核心工具" / "独立验收.py").write_text("# verifier marker\n", encoding="utf-8")
            (payload_dir / "_internal" / "核心工具" / "修改原理图属性.js").write_text("// write marker\n", encoding="utf-8")
            (payload_dir / "_internal" / "core_runtime.dat").write_text("runtime-v0.1.2\n", encoding="utf-8")

            setup_out = root / "setup_out"
            setup_out.mkdir()
            compile_res = subprocess.run(
                [
                    str(iscc),
                    f"--output-dir={setup_out}",
                    f"--define=PortableDir={payload_dir}",
                    "--define=AppVersion=0.1.2",
                    f"--define=AppIdValue={UNITTEST_ISOLATED_APP_ID}",
                    f"--define=AppNameValue={UNITTEST_ISOLATED_APP_NAME}",
                    f"--define=DefaultDirNameValue={root / 'default_dir'}",
                    "--define=OutputBaseFilenameValue=BoardGuard-UnitTest-Setup",
                    str(iss_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(compile_res.returncode, 0, msg=compile_res.stdout + "\n" + compile_res.stderr)
            setup_exe = setup_out / "BoardGuard-UnitTest-Setup.exe"
            self.assertTrue(setup_exe.is_file())

            install_dir = root / "测试安装 中文 路径"
            junction_dir = root / "junction_target_dir"
            outside_dir = root / "outside_secret_dir"
            outside_dir.mkdir()
            outside_file = outside_dir / "keep_outside.txt"
            outside_file.write_text("outside-user-data", encoding="utf-8")
            outside_hash_before = _sha256_file(outside_file)

            def _run_setup(target_dir: Path | None, log_name: str) -> tuple[int, str]:
                log_path = root / log_name
                cmd = [str(setup_exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={log_path}"]
                if target_dir is not None:
                    cmd.append(f"/DIR={target_dir}")
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
                log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                return proc.returncode, log_text

            try:
                # 1) 非已登记目录存在无关 _internal：必须安全拒绝且保留无关文件。
                foreign_internal_dir = root / "foreign_internal_case"
                (foreign_internal_dir / "_internal" / "other_pkg").mkdir(parents=True)
                foreign_file = foreign_internal_dir / "_internal" / "other_pkg" / "user_data.txt"
                foreign_file.write_text("do-not-delete-other-app", encoding="utf-8")
                foreign_hash = _sha256_file(foreign_file)
                rc1, log1 = _run_setup(foreign_internal_dir, "01_foreign_internal.log")
                self.assertNotEqual(rc1, 0, msg="已有无关 _internal 的目录必须被拒绝")
                self.assertTrue(foreign_file.is_file())
                self.assertEqual(_sha256_file(foreign_file), foreign_hash)
                self.assertFalse((foreign_internal_dir / "BoardGuard.exe").exists())
                self.assertIn("Blocked conflicting non-verified directory", log1)

                # 2) 非已登记目录存在来源不明的同名 BoardGuard.exe：必须安全拒绝且不覆盖原文件。
                foreign_exe_dir = root / "foreign_exe_case"
                foreign_exe_dir.mkdir()
                foreign_exe = foreign_exe_dir / "BoardGuard.exe"
                foreign_exe.write_bytes(b"NOT_BOARDGUARD_APP_BINARY_CONTENT")
                foreign_exe_hash = _sha256_file(foreign_exe)
                rc2, log2 = _run_setup(foreign_exe_dir, "02_foreign_exe.log")
                self.assertNotEqual(rc2, 0, msg="存在来源不明同名应用文件的目录必须被拒绝")
                self.assertEqual(_sha256_file(foreign_exe), foreign_exe_hash)
                self.assertIn("Blocked conflicting non-verified directory", log2)

                # 3) 目标路径为目录联接（重解析点）：必须安全拒绝且保护联接外部文件。
                junc_res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junction_dir), str(outside_dir)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if junc_res.returncode == 0:
                    rc3, log3 = _run_setup(junction_dir, "03_junction_blocked.log")
                    self.assertNotEqual(rc3, 0, msg="重解析点目标路径必须被拒绝")
                    self.assertEqual(_sha256_file(outside_file), outside_hash_before)
                    self.assertFalse((outside_dir / "BoardGuard.exe").exists())
                    self.assertIn("Blocked reparse point", log3)

                # 4) 正常全新安装到含中文和空格的空目录。
                rc4, log4 = _run_setup(install_dir, "04_fresh_install.log")
                self.assertEqual(rc4, 0, msg=log4)
                self.assertTrue((install_dir / "BoardGuard.exe").is_file())
                self.assertTrue((install_dir / "unins000.exe").is_file())
                test_reg = _read_hkcu_uninstall_snapshot(UNITTEST_ISOLATED_APP_ID)
                self.assertIsNotNone(test_reg)
                self.assertEqual(test_reg.get("DisplayVersion"), "0.1.2")
                self.assertEqual(_read_hkcu_uninstall_snapshot(PRODUCTION_APP_ID), prod_reg_before)

                # 5) 覆盖升级：保护 _internal 下的用户自建 TXT、用户自建子目录及同名不同内容 DLL。
                user_txt = install_dir / "_internal" / "用户自定义说明.txt"
                user_txt.write_text("用户自建笔记，升级和卸载都必须保留。\n", encoding="utf-8")
                user_txt_hash = _sha256_file(user_txt)
                user_subdir_file = install_dir / "_internal" / "用户自建目录" / "nested.txt"
                user_subdir_file.parent.mkdir(parents=True)
                user_subdir_file.write_text("nested-user-content\n", encoding="utf-8")
                user_subdir_hash = _sha256_file(user_subdir_file)
                same_name_diff_dll = install_dir / "_internal" / "api-ms-win-core-fibers-l1-1-1.dll"
                same_name_diff_dll.write_bytes(b"DIFFERENT_CONTENT_NOT_OLD_BOARDGUARD_DLL")
                same_name_diff_hash = _sha256_file(same_name_diff_dll)

                rc5, log5 = _run_setup(None, "05_verified_upgrade.log")
                self.assertEqual(rc5, 0, msg=log5)
                self.assertIn("Verified upgrade target", log5)
                self.assertIn("Preserved non-matching file", log5)
                self.assertEqual(_sha256_file(user_txt), user_txt_hash)
                self.assertEqual(_sha256_file(user_subdir_file), user_subdir_hash)
                self.assertEqual(_sha256_file(same_name_diff_dll), same_name_diff_hash)

                # 6) 隔离卸载：删除安装器部署的文件，完整保留用户无关文件与同名不同内容文件。
                unins_exe = install_dir / "unins000.exe"
                unins_res = subprocess.run(
                    [str(unins_exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(unins_res.returncode, 0)
                self.assertFalse((install_dir / "BoardGuard.exe").exists())
                self.assertIsNone(_read_hkcu_uninstall_snapshot(UNITTEST_ISOLATED_APP_ID))
                self.assertEqual(_sha256_file(user_txt), user_txt_hash)
                self.assertEqual(_sha256_file(user_subdir_file), user_subdir_hash)
                self.assertEqual(_sha256_file(same_name_diff_dll), same_name_diff_hash)
                self.assertEqual(_read_hkcu_uninstall_snapshot(PRODUCTION_APP_ID), prod_reg_before)
            finally:
                if junction_dir.exists():
                    subprocess.run(["cmd", "/c", "rmdir", str(junction_dir)], check=False)
                leftover_unins = install_dir / "unins000.exe"
                if leftover_unins.is_file():
                    subprocess.run(
                        [str(leftover_unins), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                        check=False,
                    )
                if test_start_lnk.exists():
                    test_start_lnk.unlink()
                self.assertEqual(_read_hkcu_uninstall_snapshot(PRODUCTION_APP_ID), prod_reg_before)


if __name__ == "__main__":
    unittest.main()
