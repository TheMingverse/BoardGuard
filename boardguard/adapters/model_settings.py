"""当前 Windows 用户的模型非密钥本地设置与分地址凭据目标映射。

说明：本地设置文件只保存配置选项、服务地址和模型名称，绝不写入任何 API 密钥；
所有密钥均单独存放在 Windows 凭据管理器中，并与对应服务地址绑定。
"""

from hashlib import sha256
import json
import os
from pathlib import Path

from boardguard.adapters.openai_compatible import (
    DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    DEFAULT_PLANNING_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    MODEL_PROVIDER_CUSTOM,
    MODEL_PROVIDER_DEEPSEEK,
    VALID_MODEL_PROVIDERS,
    normalize_openai_endpoint,
    validate_timeout_seconds,
)
from boardguard.core.errors import BoardGuardError

DEEPSEEK_CREDENTIAL_TARGET = "BoardGuard/DeepSeek"
CUSTOM_CREDENTIAL_PREFIX = "BoardGuard/OpenAICompat"


def default_model_settings_path(env=None):
    source_env = os.environ if env is None else env
    appdata = str(source_env.get("APPDATA", "")).strip()
    if appdata:
        return Path(appdata) / "BoardGuard" / "model_settings.json"
    return Path.home() / ".boardguard" / "model_settings.json"


def custom_endpoint_credential_target(normalized_endpoint, prefix=CUSTOM_CREDENTIAL_PREFIX):
    """为规范化后的自定义服务地址生成稳定的 Windows 凭据管理器目标名。"""
    digest = sha256(normalized_endpoint.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}/{digest}"


def default_model_settings():
    return {
        "settings_version": 1,
        "provider": MODEL_PROVIDER_DEEPSEEK,
        "custom_endpoint": "",
        "custom_model": "",
        "planning_timeout_seconds": DEFAULT_PLANNING_TIMEOUT_SECONDS,
        "connection_test_timeout_seconds": DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
    }


def _resolve_timeout_setting(raw, key, *, default_value, field_label, strict):
    if key not in raw:
        return default_value
    val = raw.get(key)
    if strict:
        return validate_timeout_seconds(
            val,
            default=None,
            min_seconds=MIN_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label=field_label,
        )
    if val is None:
        return default_value
    try:
        return validate_timeout_seconds(
            val,
            default=None,
            min_seconds=MIN_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
            field_label=field_label,
        )
    except BoardGuardError:
        return default_value


def _sanitize_settings(raw, *, strict_timeouts=False):
    base = default_model_settings()
    if not isinstance(raw, dict):
        return base
    provider = raw.get("provider")
    if isinstance(provider, str) and provider.strip() in VALID_MODEL_PROVIDERS:
        base["provider"] = provider.strip()
    endpoint = raw.get("custom_endpoint")
    if isinstance(endpoint, str):
        base["custom_endpoint"] = endpoint.strip()
    model = raw.get("custom_model")
    if isinstance(model, str):
        base["custom_model"] = model.strip()
    base["planning_timeout_seconds"] = _resolve_timeout_setting(
        raw,
        "planning_timeout_seconds",
        default_value=DEFAULT_PLANNING_TIMEOUT_SECONDS,
        field_label="模型规划请求超时",
        strict=strict_timeouts,
    )
    base["connection_test_timeout_seconds"] = _resolve_timeout_setting(
        raw,
        "connection_test_timeout_seconds",
        default_value=DEFAULT_CONNECTION_TEST_TIMEOUT_SECONDS,
        field_label="模型连接测试超时",
        strict=strict_timeouts,
    )
    return base


class ModelSettingsStore:
    """持久化当前 Windows 用户的模型非密钥配置（provider、custom_endpoint、custom_model）。"""

    def __init__(self, path=None, *, env=None):
        self.path = Path(path).resolve() if path is not None else default_model_settings_path(env=env)

    def load(self):
        if not self.path.is_file():
            return default_model_settings()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return _sanitize_settings(data)

    def save(self, settings):
        cleaned = _sanitize_settings(settings, strict_timeouts=True)
        if cleaned["custom_endpoint"]:
            # 写入前强制核验自定义服务地址，禁止将含查询参数、账号密码或格式错误的地址落盘。
            normalize_openai_endpoint(cleaned["custom_endpoint"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(cleaned, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        self.path.write_text(payload, encoding="utf-8")
        return cleaned


class InMemoryModelSettingsStore:
    """仅用于离线测试隔离的内存设置存储，不读写本机用户目录。"""

    def __init__(self, initial=None):
        self._data = _sanitize_settings(initial, strict_timeouts=False)

    def load(self):
        return dict(self._data)

    def save(self, settings):
        cleaned = _sanitize_settings(settings, strict_timeouts=True)
        if cleaned["custom_endpoint"]:
            normalize_openai_endpoint(cleaned["custom_endpoint"])
        self._data = cleaned
        return dict(self._data)


class InMemoryCredentialStore:
    """仅用于离线测试隔离的按 target 分桶内存凭据存储。"""

    def __init__(self, target, backing):
        self.target = target
        self._backing = backing

    def load(self):
        return self._backing.get(self.target)

    def save(self, secret):
        if not isinstance(secret, str) or not secret:
            raise ValueError("Invalid credential size")
        self._backing[self.target] = secret

    def clear(self):
        self._backing.pop(self.target, None)
