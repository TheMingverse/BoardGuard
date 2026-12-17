# -*- mode: python ; coding: utf-8 -*-
"""BoardGuard Windows x64 目录版（onedir）PyInstaller 打包配置。"""

import os
from pathlib import Path
import re

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

REPO_ROOT = Path(SPECPATH).resolve().parent.parent
ENTRY_SCRIPT = REPO_ROOT / "packaging" / "windows" / "boardguard_entry.py"


def _resolve_app_version():
    env_ver = os.environ.get("BOARDGUARD_APP_VERSION", "").strip()
    if re.fullmatch(r"\d+\.\d+\.\d+", env_ver):
        return env_ver
    init_text = (REPO_ROOT / "boardguard" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"(\d+\.\d+\.\d+)"', init_text, re.MULTILINE)
    if not match:
        raise RuntimeError("无法从 boardguard/__init__.py 解析 __version__")
    return match.group(1)


def _build_version_info(version_str):
    major, minor, patch = (int(part) for part in version_str.split("."))
    ver_tuple = (major, minor, patch, 0)
    file_ver_str = f"{major}.{minor}.{patch}.0"
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_tuple,
            prodvers=ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "080404B0",
                        [
                            StringStruct("CompanyName", "BoardGuard"),
                            StringStruct("FileDescription", "BoardGuard Desktop Workbench"),
                            StringStruct("FileVersion", file_ver_str),
                            StringStruct("InternalName", "BoardGuard"),
                            StringStruct("OriginalFilename", "BoardGuard.exe"),
                            StringStruct("ProductName", "BoardGuard"),
                            StringStruct("ProductVersion", version_str),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [2052, 1200])]),
        ],
    )


APP_VERSION = _resolve_app_version()
VERSION_INFO = _build_version_info(APP_VERSION)

BUNDLED_DATAS = [
    (str(REPO_ROOT / "核心工具" / "修改原理图属性.js"), "核心工具"),
    (str(REPO_ROOT / "核心工具" / "独立验收.py"), "核心工具"),
    (
        str(REPO_ROOT / "核心工具" / "规则样例" / "U2说明字段验收规则.json"),
        str(Path("核心工具") / "规则样例"),
    ),
    (
        str(REPO_ROOT / "阶段零技术验证" / "实验脚本" / "读取嘉立创工程.js"),
        str(Path("阶段零技术验证") / "实验脚本"),
    ),
    (
        str(REPO_ROOT / "阶段零技术验证" / "实验脚本" / "运行变更实验.py"),
        str(Path("阶段零技术验证") / "实验脚本"),
    ),
]

HIDDEN_IMPORTS = [
    "独立验收",
    "运行变更实验",
    "boardguard.desktop.app",
    "boardguard.desktop.review_dialog",
    "boardguard.adapters.deepseek",
    "boardguard.adapters.easyeda",
    "boardguard.adapters.model_settings",
    "boardguard.adapters.openai_compatible",
    "boardguard.adapters.windows_credentials",
    "boardguard.workflow.desktop_actions",
    "boardguard.workflow.planner",
    "boardguard.workflow.review",
    "boardguard.workflow.session",
]

a = Analysis(
    [str(ENTRY_SCRIPT)],
    pathex=[
        str(REPO_ROOT),
        str(REPO_ROOT / "核心工具"),
        str(REPO_ROOT / "阶段零技术验证" / "实验脚本"),
    ],
    binaries=[],
    datas=BUNDLED_DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BoardGuard",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=VERSION_INFO,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BoardGuard",
)
