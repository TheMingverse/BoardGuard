"""外部工具适配器（嘉立创EDA CLI、独立验收器与 DeepSeek 模型客户端）。"""

from boardguard.adapters.deepseek import (
    API_KEY_ENV_NAME,
    DEEPSEEK_API_URL,
    DEEPSEEK_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    DeepSeekClient,
    resolve_deepseek_api_key,
)
from boardguard.adapters.easyeda import (
    VERIFIER_SCRIPT,
    WRITE_SCRIPT,
    execute_whitelisted_edit,
    native_modify_attribute,
    open_project_in_gui,
    query_doctor,
    read_schematic_probe,
    resolve_cli,
    run_independent_verifier,
)

__all__ = [
    "API_KEY_ENV_NAME",
    "DEEPSEEK_API_URL",
    "DEEPSEEK_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "DeepSeekClient",
    "VERIFIER_SCRIPT",
    "WRITE_SCRIPT",
    "execute_whitelisted_edit",
    "native_modify_attribute",
    "open_project_in_gui",
    "query_doctor",
    "read_schematic_probe",
    "resolve_cli",
    "resolve_deepseek_api_key",
    "run_independent_verifier",
]
