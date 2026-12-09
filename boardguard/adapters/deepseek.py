"""DeepSeek Chat Completions 标准库适配器（固定 deepseek-flash、非流式、禁用思考）。"""

import json
import os
import socket
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from boardguard.core.errors import BoardGuardError

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_TIMEOUT_SECONDS = 30.0
API_KEY_ENV_NAME = "DEEPSEEK_API_KEY"


def _sanitize_secret(text, secret):
    if not text:
        return ""
    cleaned = str(text)
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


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


def _extract_http_error_message(raw_body, secret):
    if not raw_body:
        return ""
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return _sanitize_secret(err["message"], secret)
            if isinstance(err, str):
                return _sanitize_secret(err, secret)
            if parsed.get("message"):
                return _sanitize_secret(parsed["message"], secret)
    except json.JSONDecodeError:
        pass
    return _sanitize_secret(raw_body.strip()[:300], secret)


def _parse_chat_completion_response(raw_body, request_model, secret):
    try:
        data = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise BoardGuardError(
            "MODEL_RESPONSE_INVALID",
            f"DeepSeek 返回非 JSON 响应: {_sanitize_secret(exc, secret)}",
            exit_code=2,
        ) from exc

    if not isinstance(data, dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 响应顶层不是 JSON 对象", exit_code=2)

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 响应缺少有效的 choices[0]", exit_code=2)

    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 响应缺少有效的 choices[0].message", exit_code=2)

    raw_tool_calls = message.get("tool_calls")
    if raw_tool_calls is None:
        normalized_calls = []
    elif isinstance(raw_tool_calls, list):
        normalized_calls = []
        for item in raw_tool_calls:
            if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
                raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 返回的 tool_calls 项格式无效", exit_code=2)
            call_id = item.get("id")
            func = item["function"]
            func_name = func.get("name")
            func_args = func.get("arguments")
            if not isinstance(call_id, str) or not call_id.strip():
                raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 返回的 tool_call 缺少有效 id", exit_code=2)
            if not isinstance(func_name, str) or not func_name.strip():
                raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 返回的 tool_call 缺少函数名", exit_code=2)
            if not isinstance(func_args, str):
                raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 返回的 tool_call 参数不是字符串", exit_code=2)
            normalized_calls.append(
                {
                    "id": call_id,
                    "type": item.get("type", "function"),
                    "function": {"name": func_name, "arguments": func_args},
                }
            )
    else:
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 响应中的 tool_calls 不是列表", exit_code=2)

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 响应中的 message.content 格式无效", exit_code=2)

    return {
        "request_model": request_model,
        "response_model": data.get("model"),
        "response_id": data.get("id"),
        "finish_reason": choice.get("finish_reason"),
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else None,
        "message": {
            "role": message.get("role", "assistant"),
            "content": content,
            "tool_calls": normalized_calls,
        },
    }


class DeepSeekClient:
    """使用 Python 标准库调用 DeepSeek Chat Completions 接口的客户端。"""

    provider = "deepseek"

    def __init__(
        self,
        api_key,
        *,
        model=DEEPSEEK_MODEL,
        endpoint=DEEPSEEK_API_URL,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        credential_source="window_input",
    ):
        if not isinstance(api_key, str) or not api_key.strip():
            raise BoardGuardError("MISSING_API_KEY", "DeepSeek API Key 不能为空", exit_code=2)
        self._api_key = api_key.strip()
        self.model = model
        self.endpoint = endpoint
        self.timeout = float(timeout)
        self.credential_source = credential_source

    def chat_completions(self, messages, tools, *, max_tokens=None):
        body_dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "thinking": {"type": "disabled"},
        }
        if tools is not None:
            body_dict.update(tools=tools, tool_choice="auto")
        if max_tokens is not None:
            body_dict["max_tokens"] = max_tokens
        payload_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.endpoint,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": "BoardGuard/1.0",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw_text = response.read().decode("utf-8")
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            detail_msg = _extract_http_error_message(err_body, self._api_key)
            status = exc.code
            if status in (401, 403):
                raise BoardGuardError(
                    "MODEL_AUTH_FAILED",
                    f"DeepSeek 鉴权失败（HTTP {status}），请检查 API Key 是否有效" + (f"：{detail_msg}" if detail_msg else ""),
                    details={"http_status": status},
                    exit_code=2,
                ) from exc
            if status == 429:
                raise BoardGuardError(
                    "MODEL_RATE_LIMITED",
                    f"DeepSeek 请求触发限流（HTTP 429），请稍后重试" + (f"：{detail_msg}" if detail_msg else ""),
                    details={"http_status": status},
                    exit_code=2,
                ) from exc
            if status >= 500:
                raise BoardGuardError(
                    "MODEL_SERVICE_ERROR",
                    f"DeepSeek 服务端异常（HTTP {status}），请稍后重试" + (f"：{detail_msg}" if detail_msg else ""),
                    details={"http_status": status},
                    exit_code=2,
                ) from exc
            raise BoardGuardError(
                "MODEL_HTTP_ERROR",
                f"DeepSeek 接口请求失败（HTTP {status}）" + (f"：{detail_msg}" if detail_msg else ""),
                details={"http_status": status},
                exit_code=2,
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise BoardGuardError(
                "MODEL_TIMEOUT",
                f"请求 DeepSeek 超时（超过 {int(self.timeout)} 秒），请检查网络后重试",
                details={"timeout_seconds": self.timeout},
                exit_code=2,
            ) from exc
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise BoardGuardError(
                    "MODEL_TIMEOUT",
                    f"请求 DeepSeek 超时（超过 {int(self.timeout)} 秒），请检查网络后重试",
                    details={"timeout_seconds": self.timeout},
                    exit_code=2,
                ) from exc
            raise BoardGuardError(
                "MODEL_NETWORK_ERROR",
                f"无法连接 DeepSeek 接口：{_sanitize_secret(exc.reason, self._api_key)}",
                exit_code=2,
            ) from exc
        except OSError as exc:
            raise BoardGuardError(
                "MODEL_NETWORK_ERROR",
                f"请求 DeepSeek 发生网络错误：{_sanitize_secret(exc, self._api_key)}",
                exit_code=2,
            ) from exc

        return _parse_chat_completion_response(raw_text, self.model, self._api_key)

    def test_connection(self):
        result = self.chat_completions(
            messages=[{"role": "user", "content": "只回复 OK。"}],
            tools=None,
            max_tokens=8,
        )
        content = result["message"]["content"]
        if not content or not content.strip() or result["message"]["tool_calls"]:
            raise BoardGuardError("MODEL_RESPONSE_INVALID", "DeepSeek 未返回有效的连接测试消息", exit_code=2)
