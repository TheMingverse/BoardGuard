"""DeepSeek Chat Completions 标准库适配器（固定 deepseek-flash、非流式、禁用思考）。"""

import os

from boardguard.adapters.openai_compatible import (
    DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    DEFAULT_PLANNING_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_RUNTIME_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    MODEL_PROVIDER_DEEPSEEK,
    OpenAICompatibleClient,
    SHORT_TIMEOUT_BASELINE_SECONDS,
    no_redirect_urlopen,
    validate_timeout_seconds,
)
from boardguard.core.errors import BoardGuardError

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-flash"
API_KEY_ENV_NAME = "DEEPSEEK_API_KEY"


def urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS):
    """禁止重定向的 HTTP 发送入口，保持可被单测 patch 的模块级符号。"""
    return no_redirect_urlopen(request, timeout=timeout)


def resolve_deepseek_api_key(ui_key=None, env=None, *, saved_key=None):
    """按窗口输入、已保存密钥、环境变量的顺序选择凭证。"""
    if isinstance(ui_key, str) and ui_key.strip():
        return ui_key.strip(), "window_input"
    if isinstance(saved_key, str) and saved_key.strip():
        return saved_key.strip(), "windows_credential_manager"
    source_env = os.environ if env is None else env
    env_key = source_env.get(API_KEY_ENV_NAME, "")
    if isinstance(env_key, str) and env_key.strip():
        return env_key.strip(), f"env:{API_KEY_ENV_NAME}"
    raise BoardGuardError(
        "MISSING_API_KEY",
        f"缺少 DeepSeek 凭证：请在窗口输入 API Key，或设置本机环境变量 {API_KEY_ENV_NAME}",
        exit_code=2,
    )


class DeepSeekClient(OpenAICompatibleClient):
    """使用 Python 标准库调用 DeepSeek Chat Completions 接口的客户端。"""

    provider = MODEL_PROVIDER_DEEPSEEK
    provider_label = "DeepSeek"
    _connection_test_max_tokens = 8  # 此预设已显式关闭思考模式。

    def __init__(
        self,
        api_key,
        *,
        model=DEEPSEEK_MODEL,
        endpoint=DEEPSEEK_API_URL,
        timeout=DEFAULT_PLANNING_TIMEOUT_SECONDS,
        connection_timeout=None,
        credential_source="window_input",
    ):
        super().__init__(
            api_key,
            model=model,
            endpoint=endpoint,
            timeout=timeout,
            connection_timeout=connection_timeout,
            credential_source=credential_source,
            extra_body={"thinking": {"type": "disabled"}},
            urlopen_fn=lambda req, timeout=DEFAULT_PLANNING_TIMEOUT_SECONDS: urlopen(req, timeout=timeout),
        )
