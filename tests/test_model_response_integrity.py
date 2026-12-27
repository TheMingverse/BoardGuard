"""G-3.2c-1 非流式 Chat Completions。重复键必须从原始字符串进入正式解析器。"""

from io import BytesIO
import json
import traceback
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from boardguard.adapters.deepseek import DeepSeekClient
from boardguard.adapters.openai_compatible import OpenAICompatibleClient, parse_chat_completion_response
from boardguard.core.errors import BoardGuardError


# 直接保留 G32b 的三个原始输入，避免构造 dict 时提前抹掉重复字段。
OUTER = ('{"choices":[{"finish_reason":"tool_calls","message":{"tool_calls":[{"id":"c","type":"function",'
         '"function":{"name":"other","name":"stats","arguments":"{}"}}]}}]}')
LEGACY = ('{"choices":[{"finish_reason":"tool_calls","message":{"function_call":{"name":"other","arguments":"{}"},'
          '"tool_calls":[{"id":"c","type":"function","function":{"name":"stats","arguments":"{}"}}]}}]}')
INNER = (r'{"choices":[{"finish_reason":"tool_calls","message":{"tool_calls":[{"id":"c","type":"function",'
         r'"function":{"name":"part","arguments":"{\"ref\":\"A\",\"ref\":\"B\"}"}}]}}]}')
DUMMY = "offline-sentinel-4711"
INVALID = "MODEL_RESPONSE_INVALID"
ECHO = "MODEL_RESPONSE_CONTAINS_CREDENTIAL"


def call(name="stats", arguments="{}", cid="c"):
    return dict(id=cid, type="function", function=dict(name=name, arguments=arguments))


def body(*calls, content=None):
    msg = dict(role="assistant", content=content, tool_calls=list(calls))
    return dict(choices=[dict(index=0, finish_reason="tool_calls" if calls else "stop", message=msg)])


def parse(raw):
    return parse_chat_completion_response(raw, "offline", DUMMY)


def custom(send):
    return OpenAICompatibleClient(DUMMY, model="offline", endpoint="https://offline.invalid/v1", urlopen_fn=send)


class IntegrityTests(unittest.TestCase):
    def reject(self, raw, code=INVALID):
        with self.assertRaises(BoardGuardError) as caught:
            parse(raw)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.exit_code, 2)

    def test_original_inputs_and_exact_arguments(self):
        for raw in (OUTER, LEGACY):
            self.reject(raw)
        self.assertEqual(parse(INNER)["message"]["tool_calls"], [call("part", '{"ref":"A","ref":"B"}')])
        # 外层只做凭据回显检查，不替下游解析、清理或重写二次 JSON。
        for args in (' \n{ "ref" : "\\u00587", "ref":"B" }\t', "", "{", '{"v":NaN}', '{"v":1e9999}', "[]"):
            with self.subTest(args=args):
                item = call("part", args)
                self.assertEqual(parse(json.dumps(body(item)))["message"]["tool_calls"], [item])

    def test_duplicate_keys_at_all_levels_including_decoded_keys_and_unused_metadata(self):
        raw = json.dumps(body(call()), separators=(",", ":"))
        for field, prefix in (
            ('"choices":', r'"cho\u0069ces":[],'),
            ('"index":', '"index":0,'),
            ('"finish_reason":', '"finish_reason":"stop",'),
            ('"message":', '"message":{},'),
            ('"role":', '"role":"tool",'),
            ('"content":', '"content":"不要调用",'),
            ('"tool_calls":', '"tool_calls":[],'),
            ('"id":', '"id":"c",'),
            ('"type":', '"type":"custom",'),
            ('"function":', '"function":{"name":"other"},'),
            ('"name":', r'"n\u0061me":"other",'),
            ('"arguments":', '"arguments":"bad",'),
            ('"choices":', r'"usage":{"details":[{"a":1,"\u0061":2}]},'),
            ('"choices":', '"unused":{"k":1,"k":2},'),
        ):
            with self.subTest(field=field, prefix=prefix):
                self.assertEqual(raw.count(field), 1)
                self.reject(raw.replace(field, prefix + field))

    def test_numbers_types_unicode_and_depth_fail_as_business_errors(self):
        for token in ("NaN", "Infinity", "-Infinity", "1E999", "-3.0e400", "9" * 5000,
                      "[" * 2000 + "0" + "]" * 2000, r'"\ud800"'):
            with self.subTest(token=token[:20]):
                self.reject('{"usage":{"more":[' + token + ']},"choices":[{"message":{"content":"OK"}}]}')
        for raw in (None, 1, {}, [], "null", '""', "[]", "{", '{"choices":[]}', r'{"choices":[{"message":{"content":"\udcff"}}]}'):
            with self.subTest(raw=raw):
                self.reject(raw)

    def test_envelope_types_and_conflicting_instruction_channels(self):
        for level, changes in (
            ("root", dict(choices=[None], id=True, model=[], usage=0, created=False,
                          object="chat.completion.chunk", error={"message": "failed"}, tool_calls=[call()])),
            ("choice", dict(message=[], index=True, finish_reason=[], delta={"tool_calls": [call()]},
                            function_call=call()["function"], error="failed", text="other")),
            ("message", dict(role="tool", content=1, tool_calls={}, refusal="无法完成",
                             audio={"data": "other"}, reasoning_content=[], tool_call_id="x", command="other")),
            ("call", dict(id=123, type=False, function=[], custom={"input": "other"}, extra=42)),
            ("function", dict(name=True, arguments={}, code="other", function_call={})),
        ):
            for key, value in changes.items():
                with self.subTest(level=level, key=key):
                    obj = body(call())
                    choice = obj["choices"][0]
                    msg = choice["message"]
                    item = msg["tool_calls"][0]
                    levels = {"root": obj, "choice": choice, "message": msg, "call": item, "function": item["function"]}
                    levels[level][key] = value
                    self.reject(json.dumps(obj))
        for index in (None, 0.0, False, 1, "0"):
            obj = body(call())
            obj["choices"][0]["index"] = index
            self.reject(json.dumps(obj))
        for count in (-1, False, 0.1, "1", []):
            self.reject(json.dumps(dict(body(call()), usage=dict(total_tokens=count))))
        for other in (None, body(content="OK")["choices"][0], body(call())["choices"][0]):
            obj = body(call())
            obj["choices"].append(other)
            self.reject(json.dumps(obj))

    def test_old_protocol_is_never_silently_combined_or_executed(self):
        old = call()["function"]
        for legacy in (old, {}, [], False, 0, "", "null", " ", {"name": "other"}):
            with self.subTest(legacy=legacy):
                obj = body(call())
                obj["choices"][0]["message"]["function_call"] = legacy
                self.reject(json.dumps(obj))
        for new in (None, []):
            obj = body()
            choice = obj["choices"][0]
            choice["finish_reason"] = "function_call"
            choice["message"].update(tool_calls=new, function_call=old)
            self.reject(json.dumps(obj), "MODEL_TOOLS_UNSUPPORTED")

    def test_finish_reason_is_consistent_and_no_partial_calls_survive(self):
        for reason in (None, False, 0, "stop", "length", "content_filter", "function_call", "other", ""):
            obj = body(call())
            obj["choices"][0]["finish_reason"] = reason
            self.reject(json.dumps(obj))
        obj = body(call())
        del obj["choices"][0]["finish_reason"]
        self.reject(json.dumps(obj))
        for reason in ("tool_calls", "function_call", False, [], "", "unknown"):
            obj = body(content="OK")
            obj["choices"][0]["finish_reason"] = reason
            self.reject(json.dumps(obj))
        for content in ("另一条指令", " ", False, [], {}):
            self.reject(json.dumps(body(call(), content=content)))
        for new in (None, [], False, "", 0, {}):
            obj = body(call())
            obj["choices"][0]["message"]["tool_calls"] = new
            self.reject(json.dumps(obj))

    def test_role_type_identity_and_invalid_second_call(self):
        for role in (None, False, [], "user", "", " assistant"):
            obj = body(call())
            obj["choices"][0]["message"]["role"] = role
            self.reject(json.dumps(obj))
        for invalid in (None, 0, True, [], {}, "", " ", "x\ny", " x", "x\x00"):
            for other in (call(cid=invalid), call(name=invalid, cid="s"), dict(call(cid="s"), type=invalid)):
                self.reject(json.dumps(body(call(), other)))
        for other in (None, False, {}, call("part"), dict(call(cid="s"), type="custom"),
                      dict(call(cid="s"), index=0), dict(call(cid="s"), index=True)):
            self.reject(json.dumps(body(call(), other)))

    def test_null_placeholders_and_omitted_compatibility_defaults(self):
        for new in (None, []):
            obj = body(content='{"tool_calls":[{"name":"stats"}]}')
            obj["choices"][0]["message"].update(tool_calls=new, function_call=None)
            msg = parse(json.dumps(obj))["message"]
            self.assertEqual(msg, dict(role="assistant", tool_calls=[], content=obj["choices"][0]["message"]["content"]))
        self.assertEqual(parse('{"choices":[{"message":{"content":"OK"}}]}')["message"]["content"], "OK")
        for text in ("", None):
            obj = body(call(), content=text)
            msg = obj["choices"][0]["message"]
            msg.update(function_call=None, refusal=None, audio=None, annotations=[])
            del msg["role"], msg["tool_calls"][0]["type"]
            self.assertEqual(parse(json.dumps(obj))["message"],
                             dict(role="assistant", content=text, tool_calls=[call()]))

    def test_nonstream_deepseek_and_openai_metadata_and_order(self):
        calls = [call("part", '{"ref":"X7"}', "call_a"), call("neighbors", '{"ref":"X7"}', "call_b")]
        for provider in ("deepseek-flash", "openai-compatible"):
            with self.subTest(provider=provider):
                root = dict(body(*calls), object="chat.completion", created=1720000000, id="chatcmpl-01",
                            model=provider, system_fingerprint="fp_test", service_tier="default")
                choice = root["choices"][0]
                choice["logprobs"] = None
                msg = choice["message"]
                usage = dict(prompt_tokens=12, completion_tokens=10, total_tokens=22)
                if provider == "deepseek-flash":
                    msg.update(reasoning_content="对照用推理文本", function_call=None)
                    usage.update(prompt_cache_hit_tokens=2, prompt_cache_miss_tokens=10)
                else:
                    msg.update(refusal=None, annotations=[], audio=None)
                    usage.update(completion_tokens_details={"reasoning_tokens": 2}, prompt_tokens_details={"cached_tokens": 1})
                root["usage"] = usage
                result = parse(json.dumps(root))
                self.assertEqual(result, dict(request_model="offline", response_id="chatcmpl-01", response_model=provider,
                                              finish_reason="tool_calls", usage=usage,
                                              message=dict(role="assistant", content=None, tool_calls=calls)))
        obj = body(content="  回答 🧩\n")
        obj["choices"][0]["logprobs"] = {"content": [{"logprob": -0.5}]}
        self.assertEqual(parse(json.dumps(obj))["message"]["content"], "  回答 🧩\n")

    def test_redaction_of_raw_decoded_nested_and_invalid_data(self):
        escaped = r"\u006f" + DUMMY[1:]
        for raw, expected in (
            ("broken-" + DUMMY, ECHO),
            (json.dumps(body(content=DUMMY)).replace(DUMMY, escaped), ECHO),
            (json.dumps(body(call(arguments='{"x":"' + escaped + '","x":"overwritten"}'))), ECHO),
            (json.dumps(body(call(arguments='{"' + escaped + '":"X"}'))), ECHO),
            ('{"private-marker":1,"private-marker":2}', INVALID),
            ('{"private-marker":NaN}', INVALID),
            ('{"private-marker":' + "9" * 5000 + "}", INVALID),
            ('{"private-marker":', INVALID),
        ):
            with self.subTest(code=expected, size=len(raw)):
                try:
                    parse(raw)
                except BoardGuardError as error:
                    self.assertEqual(error.code, expected)
                    exposed = str(error.to_dict()) + repr(error) + traceback.format_exc()
                    for marker in (DUMMY, DUMMY[1:], "private-marker"):
                        self.assertNotIn(marker, exposed)
                else:
                    self.fail("响应未拦截")

    def test_malformed_arguments_and_credential_scan_limits(self):
        escaped = r"\u006f" + DUMMY[1:]
        for args, code in (
            ('{"ref":"' + escaped + '"} trailing', ECHO),
            ('{"ref":' + "7" * 5000 + "}", INVALID),
            ("[" * 2000 + "]" * 2000, INVALID),
        ):
            self.reject(json.dumps(body(call(arguments=args))), code)

    def test_http_error_text_is_not_exposed_even_for_unparsable_responses(self):
        escaped = r"\u006f" + DUMMY[1:]
        for status, raw, code in (
            (400, '{"detail":"' + escaped + '"}', "MODEL_HTTP_ERROR"),
            (400, '{"error":"' + escaped + '",', "MODEL_HTTP_ERROR"),
            (401, '{"message":"' + DUMMY + '"}', "MODEL_AUTH_FAILED"),
            (429, '{"n":' + "9" * 5000 + '}', "MODEL_RATE_LIMITED"),
            (500, "[" * 2000 + "]" * 2000, "MODEL_SERVICE_ERROR"),
            (422, '{"error":{"message":"tools not supported ' + escaped + '"}}', "MODEL_TOOLS_UNSUPPORTED"),
        ):
            with self.subTest(status=status, size=len(raw)):
                error = HTTPError("https://offline.invalid", status, DUMMY, {}, BytesIO(raw.encode()))
                try:
                    custom(Mock(side_effect=error)).chat_completions([], tools=[])
                except BoardGuardError as exc:
                    self.assertEqual((exc.code, exc.details.get("http_status")), (code, status))
                    self.assertNotIn(DUMMY[1:], str(exc.to_dict()) + traceback.format_exc())
                else:
                    self.fail("未识别 HTTP 错误")

    def test_no_empty_success_and_no_invalid_metadata(self):
        for content in (None, "", "   "):
            self.reject(json.dumps(body(content=content)))
        for bad in ({"completion_tokens_details": {"reasoning_tokens": True}},
                    {"prompt_tokens_details": False}, {"total_tokens": float("inf")}):
            self.reject(json.dumps(dict(body(call()), usage=bad)))
        obj = body(call())
        obj["choices"][0]["logprobs"] = False
        self.reject(json.dumps(obj))
        obj = body()
        obj["choices"][0]["finish_reason"] = "length"
        with self.assertRaises(BoardGuardError) as err:
            custom(lambda *a, **kw: BytesIO(json.dumps(obj).encode())).test_connection()
        self.assertEqual(err.exception.code, "MODEL_PROBE_TRUNCATED")

    def test_both_clients_share_checks_through_mock_transport(self):
        for raw, expected in ((OUTER.encode(), INVALID), (LEGACY.encode(), INVALID),
                              (b"\xff", INVALID), (DUMMY.encode(), ECHO), (b'{"choices":[{"message":{"content":"OK"}}]}', None)):
            for deepseek in (True, False):
                with self.subTest(deepseek=deepseek, size=len(raw), code=expected):
                    with patch("boardguard.adapters.deepseek.urlopen", return_value=BytesIO(raw)) as send:
                        client = DeepSeekClient(DUMMY) if deepseek else custom(send)
                        if expected:
                            with self.assertRaises(BoardGuardError) as caught:
                                client.chat_completions([], tools=[])
                            self.assertEqual(caught.exception.code, expected)
                            self.assertNotIn(DUMMY, str(caught.exception.to_dict()))
                        else:
                            self.assertEqual(client.test_connection()["message"]["content"], "OK")
                        send.assert_called_once()
                        payload = json.loads(send.call_args.args[0].data)
                        self.assertIs(payload["stream"], False)
                        self.assertEqual(payload.get("thinking"), {"type": "disabled"} if deepseek else None)
