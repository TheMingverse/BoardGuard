"""G-3.2c-2 离线专项。直接传入内层 JSON 文本，避免构造字典时先合并重名参数。"""

import json
import traceback
import unittest

from boardguard.core.errors import BoardGuardError
from boardguard.workflow.planner import _parse_tool_arguments


VALID = {
    "find_component": {"designator": "R2"},
    "get_attribute": {"component_id": "comp-r2-a", "field": "Description"},
    "propose_description": {"new_value": "新说明"},
    "propose_description_append": {"suffix": "追加"},
}


class ArgumentTests(unittest.TestCase):
    def reject(self, tool, raw, code="INVALID_TOOL_ARGUMENTS"):
        with self.assertRaises(BoardGuardError) as caught:
            _parse_tool_arguments(tool, raw)
        error = caught.exception
        self.assertEqual(error.code, code)
        self.assertNotIn("private-marker", repr(error.to_dict()))
        self.assertNotIn("private-marker", "".join(traceback.format_exception(error)))
        return error

    def test_same_and_conflicting_duplicates_including_escaped_names(self):
        for tool, args in VALID.items():
            for key, last in args.items():
                escaped = r"\u%04x" % ord(key[0]) + key[1:]
                for name in (key, escaped):
                    for first in (last, "private-marker"):
                        with self.subTest(tool=tool, key=key, name=name, first=first):
                            raw = '{"%s":%s,' % (name, json.dumps(first)) + json.dumps(args)[1:]
                            self.reject(tool, raw)

    def test_nested_duplicates_including_arrays_and_unused_fields(self):
        nested = r'[{"private-marker":"a","private\u002dmarker":"a"}]'
        for tool, args in VALID.items():
            with self.subTest(tool=tool):
                for raw in ('{"extra":' + nested + ',' + json.dumps(args)[1:],
                            '{"%s":%s}' % (next(iter(args)), nested)):
                    # 即使去掉重复检查后仍会因字段类型被拒绝，也必须能检出嵌套重名。
                    self.assertIn("重复", self.reject(tool, raw).message)

    def test_numbers_and_overflow_are_never_strings(self):
        for tool, args in VALID.items():
            for n, token in enumerate(("NaN", "Infinity", "-Infinity", "1e9999", "-1e9999",
                                       "0", "-0.0", "1e-9999", "9" * 5000)):
                with self.subTest(tool=tool, case=n):
                    self.reject(tool, json.dumps(args).replace(json.dumps(next(iter(args.values()))), token))
                    self.reject(tool, '{"extra":[%s],' % token + json.dumps(args)[1:])

    def test_raw_type_root_syntax_depth_and_unicode(self):
        for tool, args in VALID.items():
            raw = json.dumps(args)
            bad = (None, False, 1, args, [args], raw.encode(), "", " \n", "null", "true", "[]",
                   "[" + raw + "]", json.dumps(raw), raw + raw, "\ufeff" + raw, raw[:-1] + ",}",
                   '{"private-marker":', "[" * 2000 + "]" * 2000, raw.replace(":", ":/*x*/"),
                   raw.replace(json.dumps(next(iter(args.values()))), r'"\ud800"'))
            for i, value in enumerate(bad):
                with self.subTest(tool=tool, case=i):
                    self.reject(tool, value)

    def test_exact_fields_and_nonblank_string_values_only(self):
        for tool, args in VALID.items():
            with self.subTest(tool=tool):
                self.reject(tool, json.dumps({**args, "private-marker": "extra"}))
            for key in args:
                with self.subTest(tool=tool, key=key):
                    self.reject(tool, json.dumps({k: v for k, v in args.items() if k != key}))
                    for value in (None, False, True, [], {}, ["private-marker"], {"private-marker": 1},
                                  "", " \t\r\n　"):
                        self.reject(tool, json.dumps({**args, key: value}))

    def test_identifiers_and_field_are_not_repaired(self):
        self.reject("private-marker", "{}", "UNEXPECTED_TOOL_NAME")
        self.reject("find_component", '{"designator":" R2"}')
        self.reject("get_attribute", '{"component_id":"comp-r2-a ","field":"Description"}')
        for field in ("Value", "description", " Description", "Description\n", "private-marker"):
            self.reject("get_attribute", json.dumps({**VALID["get_attribute"], "field": field}),
                        "UNSUPPORTED_QUERY_FIELD")

    def test_exact_strings_and_escapes_are_not_interpreted_twice(self):
        for tool, args in VALID.items():
            with self.subTest(tool=tool):
                raw = " \n" + json.dumps(args, ensure_ascii=False) + "\r\t"
                self.assertEqual(_parse_tool_arguments(tool, raw), args)
        for tool, key in (("propose_description", "new_value"), ("propose_description_append", "suffix")):
            literal = ' \r\n\t　"\\u0041" NaN Infinity 1e9999 {"x":1,"x":2} e\u0301 🔍  '
            raw = json.dumps({key: literal}).replace(key, r"\u%04x" % ord(key[0]) + key[1:])
            self.assertEqual(_parse_tool_arguments(tool, raw), {key: literal})
