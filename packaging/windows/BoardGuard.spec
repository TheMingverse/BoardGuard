# -*- mode: python ; coding: utf-8 -*-
"""BoardGuard Windows x64 目录版（onedir）PyInstaller 打包配置。"""

from pathlib import Path

REPO_ROOT = Path(SPECPATH).resolve().parent.parent
ENTRY_SCRIPT = REPO_ROOT / "packaging" / "windows" / "boardguard_entry.py"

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
