"""BoardGuard 运行时资源目录、归档路径与打包子进程工具。

源码运行模式沿用仓库相对路径；PyInstaller 打包运行模式（`sys.frozen`）下：
- 只读随包资源（嘉立创脚本、验收模块、公开规则样例）从 `sys._MEIPASS` 定位；
- 任务证据与独立审查报告默认写入当前 Windows 用户的 `%LOCALAPPDATA%\\BoardGuard\\运行归档`；
- 独立验收子进程由打包后的 `BoardGuard.exe` 经内部参数分发，不再依赖宿主机 Python。
"""

import os
from pathlib import Path
import subprocess
import sys

INTERNAL_VERIFY_FLAG = "--boardguard-internal-verify"


def is_frozen():
    """返回当前是否运行于 PyInstaller 等冻结可执行文件环境。"""
    return bool(getattr(sys, "frozen", False))


def get_resource_root():
    """返回只读运行资源根目录：源码模式为仓库根，打包模式为 `_MEIPASS`。"""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_core_tools_dir():
    return get_resource_root() / "核心工具"


def get_phase0_scripts_dir():
    return get_resource_root() / "阶段零技术验证" / "实验脚本"


def get_rules_dir():
    return get_core_tools_dir() / "规则样例"


def get_write_script():
    return get_core_tools_dir() / "修改原理图属性.js"


def get_probe_script():
    return get_phase0_scripts_dir() / "读取嘉立创工程.js"


def get_verifier_script():
    return get_core_tools_dir() / "独立验收.py"


def get_default_archive_root(env=None):
    """返回任务证据与独立审查报告的默认保存根目录。"""
    if is_frozen():
        source_env = os.environ if env is None else env
        local_appdata = str(source_env.get("LOCALAPPDATA", "")).strip()
        if local_appdata:
            return Path(local_appdata) / "BoardGuard" / "运行归档"
        return Path.home() / "AppData" / "Local" / "BoardGuard" / "运行归档"
    return get_resource_root() / "阶段零技术验证" / "运行归档"


def ensure_runtime_import_paths():
    """确保核心工具与 Phase 0 实验脚本目录可被导入（源码与打包目录均适用）。"""
    for directory in (get_core_tools_dir(), get_phase0_scripts_dir()):
        if directory.is_dir():
            text = str(directory)
            if text not in sys.path:
                sys.path.insert(0, text)


def subprocess_no_window_kwargs():
    """在 Windows 上避免 GUI 模式调用 CLI 或内部子进程时闪出控制台黑框。"""
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            return {"creationflags": flag}
    return {}


def subprocess_utf8_env(env=None):
    """为子进程补齐 UTF-8 标准流环境变量，避免中文路径在无 `-X utf8` 时乱码。"""
    merged = dict(os.environ if env is None else env)
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    return merged


def configure_utf8_stdio():
    """在标准输出/错误流存在时尽量切换为 UTF-8 编码（兼容无控制台 GUI 进程）。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
