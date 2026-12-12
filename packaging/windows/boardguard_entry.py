"""BoardGuard Windows 自包含测试版入口（桌面窗口 + 内部独立验收子进程分发）。"""

import sys

from boardguard.core.paths import (
    INTERNAL_VERIFY_FLAG,
    configure_utf8_stdio,
    ensure_runtime_import_paths,
)


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == INTERNAL_VERIFY_FLAG:
        # 内部验收子进程无需加载 Tkinter，直接执行独立验收器并沿用原退出码。
        configure_utf8_stdio()
        ensure_runtime_import_paths()
        from 独立验收 import main as verifier_main

        return verifier_main(raw_argv[1:])

    from boardguard.desktop.app import main as desktop_main

    return desktop_main(raw_argv)


if __name__ == "__main__":
    raise SystemExit(main())
