"""允许通过 `python -B -X utf8 -m boardguard` 调用命令行工具。"""

from boardguard.cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())
