"""结构化错误定义，供 CLI、Skill 与桌面端统一解析。"""


class BoardGuardError(RuntimeError):
    """带机器可读错误码和退出码的 BoardGuard 业务/环境异常。"""

    def __init__(self, code, message, details=None, exit_code=1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code

    def to_dict(self):
        payload = {
            "ok": False,
            "error_code": self.code,
            "error": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload
