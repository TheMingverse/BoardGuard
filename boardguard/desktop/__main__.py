"""允许通过 `python -B -X utf8 -m boardguard.desktop` 启动桌面窗口。"""

from boardguard.desktop.app import main

if __name__ == "__main__":
    raise SystemExit(main())
