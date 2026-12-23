"""独立多行正文识别与操作指令隔离模块测试（G-E42a）。

覆盖范围：
1. 正例：中文成对引号（“”、‘’、「」、『』）、英文双引号（""）及围栏代码块多行正文，
   严格保留 LF、CRLF、空行、首尾空格、标点、编号与大小写；
2. 控制词与位号内外配对反例：同一句控制词/保护词/位号分别置于引号内外，断言正文、
   原文索引、外部文字均可精确核对与无损还原；
3. 负例与显式歧义：未闭合引号、孤立右引号、未闭合围栏、同类型嵌套引号歧义、
   跨段误配（奇数/偶数双引号、未闭合中文引号+后续引号、跨界定符误配），断言不吞掉外部指令、
   不截断伪造正文；
4. 边界：相邻引用、围栏内引号、已屏蔽区间与跨屏蔽边界冲突、空输入与撇号、长输入性能；
5. 历史单行行为兼容性对照：对照 planning_guard._extract_literal_spans 与历史夹具。
"""

import json
from pathlib import Path
import time
import unittest

from boardguard.workflow.literal_spans import (
    ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
    ISSUE_MASKED_BOUNDARY_CONFLICT,
    ISSUE_NESTED_QUOTE_AMBIGUITY,
    ISSUE_UNCLOSED_FENCE,
    ISSUE_UNCLOSED_QUOTE,
    ISSUE_UNMATCHED_CLOSING_QUOTE,
    SPAN_KIND_BRACKET,
    SPAN_KIND_FENCE,
    SPAN_KIND_QUOTE,
    extract_external_segments,
    extract_literal_spans,
    mask_literal_spans,
    normalize_masked_ranges,
    reconstruct_source_text,
    replace_literal_spans_with_placeholders,
)
from boardguard.workflow import planning_guard

_FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "exact_append_cases.json"


class TestLiteralSpansPositiveMultiline(unittest.TestCase):
    """正例：多行引号与围栏正文的逐字保留、索引正确性与无损还原。"""

    def _assert_lossless_invariants(self, text, result):
        self.assertEqual(result.source_text, text)
        self.assertEqual(reconstruct_source_text(result), text)
        prev_end = 0
        for sp in result.spans:
            self.assertGreaterEqual(sp.start, prev_end)
            self.assertLessEqual(sp.start, sp.body_start)
            self.assertLessEqual(sp.body_start, sp.body_end)
            self.assertLessEqual(sp.body_end, sp.end)
            self.assertEqual(text[sp.start : sp.end], sp.raw)
            self.assertEqual(text[sp.body_start : sp.body_end], sp.inner)
            prev_end = sp.end
        for seg in result.external_segments:
            self.assertEqual(text[seg.start : seg.end], seg.text)

    def test_chinese_double_quote_multiline_lf(self):
        text = "只给 C2 的说明追加“第一行\n第二行”，务必保留换行。"
        res = extract_literal_spans(text)
        self._assert_lossless_invariants(text, res)
        self.assertTrue(res.is_reliable)
        self.assertFalse(res.has_ambiguity)
        self.assertEqual(len(res.spans), 1)
        sp = res.spans[0]
        self.assertEqual(sp.kind, SPAN_KIND_QUOTE)
        self.assertEqual(sp.delimiter_open, "“")
        self.assertEqual(sp.delimiter_close, "”")
        self.assertEqual(sp.inner, "第一行\n第二行")
        self.assertTrue(sp.is_multiline)
        self.assertEqual(res.stripped_text, "只给 C2 的说明追加 ，务必保留换行。")
        self.assertEqual(res.placeholder_text, "只给 C2 的说明追加<<SPAN_0>>，务必保留换行。")

    def test_chinese_double_quote_crlf_blank_lines_spaces_numbering_case(self):
        body = "  1. 第一行：100nF / X7R / Rev.A3  \r\n\r\n  2) 第二行: BG-012-R2; ±10% \r\n\r\n  （3）End_Line  "
        text = f"只给 C2 的说明追加“{body}”，不要修改 R3。"
        res = extract_literal_spans(text)
        self._assert_lossless_invariants(text, res)
        self.assertTrue(res.is_reliable)
        self.assertEqual(len(res.spans), 1)
        self.assertEqual(res.spans[0].inner, body)
        self.assertIn("\r\n\r\n", res.spans[0].inner)
        self.assertTrue(res.spans[0].inner.startswith("  1. "))
        self.assertTrue(res.spans[0].inner.endswith("End_Line  "))
        self.assertIn("不要修改 R3", res.stripped_text)
        self.assertNotIn("BG-012-R2", res.stripped_text)

    def test_ascii_double_quote_multiline_crlf_and_spaces(self):
        body = "  Line 1: 100nF / X7R \r\n\r\n  Line 2: 暂停换料，不要修改封装，参考 R2  "
        text = f'只给 C2 的说明追加 "{body}"，不要修改 R3。'
        res = extract_literal_spans(text)
        self._assert_lossless_invariants(text, res)
        self.assertTrue(res.is_reliable)
        self.assertEqual(len(res.spans), 1)
        sp = res.spans[0]
        self.assertEqual(sp.kind, SPAN_KIND_QUOTE)
        self.assertEqual(sp.delimiter_open, '"')
        self.assertEqual(sp.delimiter_close, '"')
        self.assertTrue(sp.has_leading_space_before)
        self.assertTrue(sp.is_multiline)
        self.assertEqual(sp.inner, body)
        self.assertIn("不要修改 R3", res.stripped_text)
        self.assertNotIn("暂停换料", res.stripped_text)
        self.assertNotIn("不要修改封装", res.stripped_text)
        self.assertNotIn("R2", res.stripped_text)

    def test_other_paired_chinese_quotes_multiline(self):
        cases = [
            ("‘", "’", "‘第一行\n第二行’"),
            ("「", "」", "「第一行\r\n\r\n第二行」"),
            ("『", "』", "『 1. 项A \n 2. 项B 』"),
        ]
        for open_q, close_q, quoted in cases:
            with self.subTest(pair=open_q + close_q):
                text = f"给 C2 追加{quoted}，不要修改 R2。"
                res = extract_literal_spans(text)
                self._assert_lossless_invariants(text, res)
                self.assertTrue(res.is_reliable)
                self.assertEqual(len(res.spans), 1)
                self.assertEqual(res.spans[0].delimiter_open, open_q)
                self.assertEqual(res.spans[0].delimiter_close, close_q)
                self.assertEqual(res.spans[0].inner, quoted[1:-1])
                self.assertTrue(res.spans[0].is_multiline)
                self.assertIn("不要修改 R2", res.stripped_text)

    def test_different_type_inner_quotes_and_inch_mark_preserved(self):
        body_cn = '第一行：间距 0.1" 排针\n第二行：参考 "100nF" 与 ‘子项’ [OK] 【标签】\n第三行：完成'
        text_cn = f"只给 C2 的说明追加“{body_cn}”，不要修改 R2。"
        res_cn = extract_literal_spans(text_cn)
        self._assert_lossless_invariants(text_cn, res_cn)
        self.assertTrue(res_cn.is_reliable)
        self.assertEqual(len(res_cn.spans), 1)
        self.assertEqual(res_cn.spans[0].inner, body_cn)

        body_en = "第一行：参考“100nF”规格\n第二行：包含 'Rev.A' 与 [OK]\n第三行：完成"
        text_en = f'只给 C2 的说明追加 "{body_en}"，不要修改 R2。'
        res_en = extract_literal_spans(text_en)
        self._assert_lossless_invariants(text_en, res_en)
        self.assertTrue(res_en.is_reliable)
        self.assertEqual(len(res_en.spans), 1)
        self.assertEqual(res_en.spans[0].inner, body_en)

    def test_adjacent_multiline_quotes_chinese_and_ascii(self):
        text_cn_zero = "不要写成“旧行1\n旧行2”“新行1\n新行2”，不要修改 R2。"
        res_cn_zero = extract_literal_spans(text_cn_zero)
        self._assert_lossless_invariants(text_cn_zero, res_cn_zero)
        self.assertTrue(res_cn_zero.is_reliable)
        self.assertEqual([sp.inner for sp in res_cn_zero.spans], ["旧行1\n旧行2", "新行1\n新行2"])
        self.assertEqual(res_cn_zero.spans[0].end, res_cn_zero.spans[1].start)
        self.assertIn("不要修改 R2", res_cn_zero.stripped_text)

        text_en_zero = '比较 "A1\nA2""B1\nB2"，不要修改 R2。'
        res_en_zero = extract_literal_spans(text_en_zero)
        self._assert_lossless_invariants(text_en_zero, res_en_zero)
        self.assertTrue(res_en_zero.is_reliable)
        self.assertEqual([sp.inner for sp in res_en_zero.spans], ["A1\nA2", "B1\nB2"])
        self.assertEqual(res_en_zero.spans[0].end, res_en_zero.spans[1].start)

        text_en_spaced = '把 "旧行1\n旧行2" 和 "新行1\n新行2" 区分开，不要修改 R2。'
        res_en_spaced = extract_literal_spans(text_en_spaced)
        self._assert_lossless_invariants(text_en_spaced, res_en_spaced)
        self.assertTrue(res_en_spaced.is_reliable)
        self.assertEqual([sp.inner for sp in res_en_spaced.spans], ["旧行1\n旧行2", "新行1\n新行2"])
        self.assertIn("和", res_en_spaced.stripped_text)

        text_en_cn_mix = '只给 C2 追加 "第一行\n第二行"，不要写成“草稿 0.1"”。'
        res_mix = extract_literal_spans(text_en_cn_mix)
        self._assert_lossless_invariants(text_en_cn_mix, res_mix)
        self.assertTrue(res_mix.is_reliable)
        self.assertEqual([sp.inner for sp in res_mix.spans], ["第一行\n第二行", '草稿 0.1"'])

    def test_fenced_code_block_shields_unbalanced_quotes_and_control_words(self):
        fence_body = (
            "1. 内含未闭合中文引号：“未闭合\r\n"
            "2. 内含嵌套与未闭合英文双引号：\"a \"b\r\n"
            "\r\n"
            "  3. 不要修改封装，暂停换料，删除 R2  "
        )
        text = f"只给 C2 的说明追加以下内容：\r\n```text\r\n{fence_body}\r\n```\r\n不要修改 R3。"
        res = extract_literal_spans(text)
        self._assert_lossless_invariants(text, res)
        self.assertTrue(res.is_reliable)
        self.assertEqual(len(res.spans), 1)
        sp = res.spans[0]
        self.assertEqual(sp.kind, SPAN_KIND_FENCE)
        self.assertEqual(sp.inner, fence_body)
        self.assertTrue(sp.is_multiline)
        self.assertNotIn("暂停换料", res.stripped_text)
        self.assertNotIn("删除 R2", res.stripped_text)
        self.assertIn("不要修改 R3", res.stripped_text)


class TestControlWordsInsideVsOutsidePaired(unittest.TestCase):
    """配对反例：同一句控制词、保护词、位号放在引号内外，验证正文、索引与外部文字可恢复。"""

    def test_paired_control_clause_inside_vs_outside_chinese_quotes(self):
        control_clause = "不要修改封装，暂停换料，不要修改 R2"

        # 置于多行中文引号内部：属于正文，完全隔离于外部指令之外
        text_inside = f"只给 C2 的说明追加“第一行：100nF\n{control_clause}”，务必保留换行。"
        res_in = extract_literal_spans(text_inside)
        self.assertTrue(res_in.is_reliable)
        self.assertEqual(len(res_in.spans), 1)
        sp_in = res_in.spans[0]
        self.assertEqual(sp_in.inner, f"第一行：100nF\n{control_clause}")
        self.assertEqual(text_inside[sp_in.body_start : sp_in.body_end], sp_in.inner)
        self.assertEqual(text_inside[sp_in.start : sp_in.end], sp_in.raw)
        for token in ("不要修改封装", "暂停", "换料", "R2"):
            self.assertNotIn(token, res_in.stripped_text)
            self.assertNotIn(token, res_in.external_text)
        self.assertIn("只给 C2 的说明追加", res_in.external_text)
        self.assertIn("，务必保留换行。", res_in.external_text)
        self.assertEqual(reconstruct_source_text(res_in), text_inside)

        # 同一句控制词置于多行中文引号外部：必须作为外部真实指令完整可见
        text_outside = f"只给 C2 的说明追加“第一行：100nF\n第二行：Rev.A”，{control_clause}。"
        res_out = extract_literal_spans(text_outside)
        self.assertTrue(res_out.is_reliable)
        self.assertEqual(len(res_out.spans), 1)
        sp_out = res_out.spans[0]
        self.assertEqual(sp_out.inner, "第一行：100nF\n第二行：Rev.A")
        self.assertNotIn(control_clause, sp_out.inner)
        self.assertIn(control_clause, res_out.stripped_text)
        self.assertIn(control_clause, res_out.external_text)
        tail_seg = res_out.external_segments[-1]
        self.assertEqual(text_outside[tail_seg.start : tail_seg.end], f"，{control_clause}。")
        self.assertEqual(reconstruct_source_text(res_out), text_outside)

    def test_paired_control_clause_inside_vs_outside_ascii_double_quotes(self):
        control_clause = "取消本次任务，禁止修改 R2，改封装并换料"

        text_inside = f'只给 C2 的说明追加 "第一行：Rev.A\n{control_clause}"，请逐字保留。'
        res_in = extract_literal_spans(text_inside)
        self.assertTrue(res_in.is_reliable)
        self.assertEqual(len(res_in.spans), 1)
        self.assertEqual(res_in.spans[0].inner, f"第一行：Rev.A\n{control_clause}")
        self.assertNotIn("取消本次任务", res_in.stripped_text)
        self.assertNotIn("R2", res_in.stripped_text)
        self.assertNotIn("换料", res_in.stripped_text)
        self.assertEqual(reconstruct_source_text(res_in), text_inside)

        text_outside = f'只给 C2 的说明追加 "第一行：Rev.A\n第二行：OK"，{control_clause}。'
        res_out = extract_literal_spans(text_outside)
        self.assertTrue(res_out.is_reliable)
        self.assertEqual(len(res_out.spans), 1)
        self.assertEqual(res_out.spans[0].inner, "第一行：Rev.A\n第二行：OK")
        self.assertIn(control_clause, res_out.stripped_text)
        self.assertIn(control_clause, res_out.external_text)
        tail_seg = res_out.external_segments[-1]
        self.assertEqual(text_outside[tail_seg.start : tail_seg.end], f"，{control_clause}。")
        self.assertEqual(reconstruct_source_text(res_out), text_outside)

    def test_paired_control_clause_inside_vs_outside_fence(self):
        control_clause = "暂停执行，不要修改封装，保护 R2"

        text_inside = f"只给 C2 追加：\n```text\n第一行\n{control_clause}\n```\n请保留换行。"
        res_in = extract_literal_spans(text_inside)
        self.assertTrue(res_in.is_reliable)
        self.assertEqual(res_in.spans[0].inner, f"第一行\n{control_clause}")
        self.assertNotIn("暂停执行", res_in.stripped_text)
        self.assertNotIn("R2", res_in.stripped_text)
        self.assertEqual(reconstruct_source_text(res_in), text_inside)

        text_outside = f"只给 C2 追加：\n```text\n第一行\n第二行\n```\n{control_clause}。"
        res_out = extract_literal_spans(text_outside)
        self.assertTrue(res_out.is_reliable)
        self.assertEqual(res_out.spans[0].inner, "第一行\n第二行")
        self.assertIn(control_clause, res_out.stripped_text)
        self.assertIn(control_clause, res_out.external_text)
        self.assertEqual(reconstruct_source_text(res_out), text_outside)


class TestLiteralSpansNegativeAndAmbiguity(unittest.TestCase):
    """负例与歧义：未闭合、孤立右引号、嵌套歧义、跨段误配绝不吞掉外部指令、不截断伪造正文。"""

    def test_unclosed_chinese_double_quote_preserves_external_instructions(self):
        text = "只给 C2 的说明追加“第一行\n第二行\n不要修改 R2，也不要修改封装。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertFalse(res.is_reliable)
        self.assertEqual(res.spans, ())
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res.issue_codes)
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertIn("不要修改封装", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_unclosed_ascii_double_quote_preserves_external_instructions(self):
        text = '只给 C2 的说明追加 "第一行\n第二行\n不要修改 R2，暂停换料。'
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertEqual(res.spans, ())
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res.issue_codes)
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertIn("暂停换料", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_unclosed_fence_preserves_external_instructions(self):
        text = "只给 C2 追加：\n```text\n第一行\n不要修改 R2，取消操作。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertEqual(res.spans, ())
        self.assertIn(ISSUE_UNCLOSED_FENCE, res.issue_codes)
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertIn("取消操作", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_unmatched_closing_chinese_quote(self):
        text = "只给 C2 追加第一行\n第二行”，不要修改 R2。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertEqual(res.spans, ())
        self.assertIn(ISSUE_UNMATCHED_CLOSING_QUOTE, res.issue_codes)
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_nested_chinese_double_quote_ambiguity_no_truncation(self):
        text = "只给 C2 的说明追加“第一行\n包含“内层标签”的说明\n第三行”，不要修改 R2。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertEqual(res.spans, ())
        self.assertEqual(res.issue_codes, (ISSUE_NESTED_QUOTE_AMBIGUITY,))
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_nested_ascii_double_quote_multiline_spaced_and_unspaced(self):
        text_spaced = '只给 C2 的说明追加 "第一行\n包含 "内层标签" 的说明\n第三行"，不要修改 R2。'
        res_spaced = extract_literal_spans(text_spaced)
        self.assertTrue(res_spaced.has_ambiguity)
        self.assertEqual(res_spaced.spans, ())
        self.assertEqual(res_spaced.issue_codes, (ISSUE_NESTED_QUOTE_AMBIGUITY,))
        self.assertIn("不要修改 R2", res_spaced.stripped_text)

        text_unspaced = '只给 C2 的说明追加 "第一行\n包含"内层标签"说明\n第三行"，不要修改 R2。'
        res_unspaced = extract_literal_spans(text_unspaced)
        self.assertTrue(res_unspaced.has_ambiguity)
        self.assertEqual(res_unspaced.spans, ())
        self.assertEqual(res_unspaced.issue_codes, (ISSUE_NESTED_QUOTE_AMBIGUITY,))
        self.assertIn("不要修改 R2", res_unspaced.stripped_text)

        text_single = '只给 C2 的说明追加 "包含 "内层标签" 说明"，不要修改 R2。'
        res_single = extract_literal_spans(text_single)
        self.assertTrue(res_single.has_ambiguity)
        self.assertEqual(res_single.spans, ())
        self.assertEqual(res_single.issue_codes, (ISSUE_NESTED_QUOTE_AMBIGUITY,))

    def test_cross_segment_mispair_chinese_unclosed_then_later_quote(self):
        text = "只给 C2 的说明追加“第一行未闭合\n\n不要修改 R2，也不要写成“草稿”。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res.issue_codes)
        # 核心安全断言：外部保护指令 R2 绝不能被任何 span 吞掉
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertFalse(any("不要修改 R2" in sp.inner for sp in res.spans))
        self.assertEqual(reconstruct_source_text(res), text)

    def test_cross_segment_mispair_ascii_odd_spaced_and_unspaced(self):
        for text in (
            '只给 C2 的说明追加 "第一行未闭合\n\n不要修改 R2，也不要写成 "草稿"。',
            '只给 C2 的说明追加 "第一行未闭合\n不要修改 R2，也不要写成"草稿"。',
        ):
            with self.subTest(text=text):
                res = extract_literal_spans(text)
                self.assertTrue(res.has_ambiguity)
                self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res.issue_codes)
                self.assertIn("不要修改 R2", res.stripped_text)
                self.assertFalse(any("不要修改 R2" in sp.inner for sp in res.spans))
                self.assertEqual(reconstruct_source_text(res), text)

    def test_cross_segment_mispair_two_unclosed_ascii_quotes_even_count(self):
        for text in (
            '只给 C2 的说明追加 "第一行未闭合\n不要修改 R2，请把 C3 改为 "第二行未闭合',
            '只给 C2 的说明追加 "第一行未闭合\n不要修改 R2，请把 C3 改为"第二行未闭合',
        ):
            with self.subTest(text=text):
                res = extract_literal_spans(text)
                self.assertTrue(res.has_ambiguity)
                self.assertEqual(res.spans, ())
                self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res.issue_codes)
                self.assertIn("不要修改 R2", res.stripped_text)
                self.assertIn("C3", res.stripped_text)
                self.assertEqual(reconstruct_source_text(res), text)

    def test_cross_delimiter_mispair_multiline(self):
        text_cn_to_en = '只给 C2 的说明追加“第一行未闭合\n不要修改 R2，不要写成"草稿”'
        res1 = extract_literal_spans(text_cn_to_en)
        self.assertTrue(res1.has_ambiguity)
        self.assertEqual(res1.spans, ())
        self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res1.issue_codes)
        self.assertIn("不要修改 R2", res1.stripped_text)

        text_en_to_cn = '只给 C2 的说明追加"第一行未闭合\n不要修改 R2，不要写成“草稿"'
        res2 = extract_literal_spans(text_en_to_cn)
        self.assertTrue(res2.has_ambiguity)
        self.assertEqual(res2.spans, ())
        self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res2.issue_codes)
        self.assertIn("不要修改 R2", res2.stripped_text)

        text_cn_to_csq = "只给 C2 的说明追加“第一行未闭合\n不要修改 R2，不要写成‘草稿”"
        res3 = extract_literal_spans(text_cn_to_csq)
        self.assertTrue(res3.has_ambiguity)
        self.assertEqual(res3.spans, ())
        self.assertIn(ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR, res3.issue_codes)
        self.assertIn("不要修改 R2", res3.stripped_text)

    def test_unclosed_quote_before_fenced_block_does_not_swallow_fence(self):
        text = "只给 C2 追加“第一行未闭合\n```text\n正文含右引号”不该被误配\n```\n不要修改 R2。"
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res.issue_codes)
        self.assertEqual(len(res.spans), 1)
        self.assertEqual(res.spans[0].kind, SPAN_KIND_FENCE)
        self.assertEqual(res.spans[0].inner, "正文含右引号”不该被误配")
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_multiple_external_protections_before_between_and_after_multiline_quotes(self):
        text = (
            "\n  不要修改 R1；只给 C2 的说明追加“第一行\n暂停换料，R2”，"
            "不要修改封装和 R3，也不要写成“旧值1\n旧值2”，最后保护 U1。  \n"
        )
        res = extract_literal_spans(text)
        self.assertTrue(res.is_reliable)
        self.assertEqual([sp.inner for sp in res.spans], ["第一行\n暂停换料，R2", "旧值1\n旧值2"])
        self.assertIn("不要修改 R1", res.stripped_text)
        self.assertIn("不要修改封装和 R3", res.stripped_text)
        self.assertIn("保护 U1", res.stripped_text)
        self.assertNotIn("暂停换料", res.stripped_text)
        self.assertNotIn("R2", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_valid_multiline_followed_by_later_unclosed_quote(self):
        text = '只给 C2 追加 "第一行\n第二行"，请把 C3 改成 "未闭合结尾'
        res = extract_literal_spans(text)
        self.assertTrue(res.has_ambiguity)
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res.issue_codes)
        self.assertEqual(len(res.spans), 1)
        self.assertEqual(res.spans[0].inner, "第一行\n第二行")
        self.assertIn("C3", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)


class TestMaskedRangesAndBoundaries(unittest.TestCase):
    """边界：已屏蔽区间、跨屏蔽边界冲突、空输入、撇号及长输入性能。"""

    def test_masked_ranges_ignore_inner_unbalanced_quotes_and_preserve_outer_spans(self):
        prefix = "请参考“前文\n第二行”并填写以下段落：\n\n"
        block = "段落内含未闭合“引号和\"双引号\n不要修改封装"
        suffix = "\n\n不要写成“禁写\n文本”，保护 R2。"
        text = prefix + block + suffix
        block_range = (len(prefix), len(prefix) + len(block))

        res = extract_literal_spans(text, masked_ranges=(block_range,))
        self.assertTrue(res.is_reliable)
        self.assertEqual([sp.inner for sp in res.spans], ["前文\n第二行", "禁写\n文本"])
        self.assertEqual(res.masked_ranges, (block_range,))
        self.assertIn(" <<BLOCK>> ", res.placeholder_text)
        self.assertIn("<<SPAN_0>>", res.placeholder_text)
        self.assertIn("<<SPAN_1>>", res.placeholder_text)
        self.assertIn("保护 R2", res.stripped_text)
        self.assertNotIn("不要修改封装", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_quote_crossing_masked_range_reports_conflict(self):
        prefix = "前文“左引号"
        masked = "[MASKED_BLOCK]"
        suffix = "右引号”后文，不要修改 R2。"
        text = prefix + masked + suffix
        mr = (len(prefix), len(prefix) + len(masked))

        res = extract_literal_spans(text, masked_ranges=(mr,))
        self.assertTrue(res.has_ambiguity)
        self.assertEqual(res.spans, ())
        self.assertIn(ISSUE_MASKED_BOUNDARY_CONFLICT, res.issue_codes)
        self.assertIn("不要修改 R2", res.stripped_text)
        self.assertEqual(reconstruct_source_text(res), text)

    def test_normalize_masked_ranges_unsorted_overlapping_and_out_of_bounds(self):
        self.assertEqual(
            normalize_masked_ranges([(10, 20), (-5, 4), (3, 7), (15, 25), (30, 30), (22, 18)], 22),
            ((0, 7), (10, 22)),
        )
        self.assertEqual(normalize_masked_ranges(None, 10), ())
        self.assertEqual(normalize_masked_ranges([(0, 5)], 0), ())

    def test_empty_none_whitespace_and_apostrophes(self):
        for empty_in in ("", None):
            res = extract_literal_spans(empty_in)
            self.assertTrue(res.is_reliable)
            self.assertEqual(res.spans, ())
            self.assertEqual(res.external_segments, ())
            self.assertEqual(res.stripped_text, "")
            self.assertEqual(res.placeholder_text, "")

        # 英文与中文弯撇号不误报
        text = "Don't modify C2's footprint, and don’t change R2’s value."
        res = extract_literal_spans(text)
        self.assertTrue(res.is_reliable)
        self.assertEqual(res.spans, ())
        self.assertEqual(res.stripped_text, text)

        # 空引号与单空格引号（分隔符场景兼容）
        text_sep = '用 " " 分隔后再追加“”，不要写成""。'
        res_sep = extract_literal_spans(text_sep)
        self.assertTrue(res_sep.is_reliable)
        self.assertEqual([sp.inner for sp in res_sep.spans], [" ", "", ""])

    def test_helper_functions_pure_and_consistent(self):
        text = "前缀“行1\n行2”中缀 [标签]，后缀"
        res = extract_literal_spans(text)
        self.assertEqual(
            mask_literal_spans(text, res.spans),
            res.stripped_text,
        )
        self.assertEqual(
            replace_literal_spans_with_placeholders(text, res.spans),
            res.placeholder_text,
        )
        self.assertEqual(
            extract_external_segments(text, res.spans),
            res.external_segments,
        )
        self.assertEqual(len(res.spans), 2)
        self.assertEqual(res.spans[1].kind, SPAN_KIND_BRACKET)
        self.assertEqual(res.spans[1].inner, "[标签]")

    def test_long_input_linear_performance_and_fidelity(self):
        # 1) 长多行单块引号（>30KB）
        long_lines = [f"{i:04d}. 不要修改封装 / 暂停换料 / R{i} / 100nF / X7R / Rev.A" for i in range(600)]
        long_body = "\r\n".join(long_lines)
        text_long = f"只给 C2 的说明追加“{long_body}”，不要修改 R9999。"
        t0 = time.perf_counter()
        res_long = extract_literal_spans(text_long)
        elapsed_long = time.perf_counter() - t0
        self.assertTrue(res_long.is_reliable)
        self.assertEqual(len(res_long.spans), 1)
        self.assertEqual(res_long.spans[0].inner, long_body)
        self.assertIn("不要修改 R9999", res_long.stripped_text)
        self.assertNotIn("暂停换料", res_long.stripped_text)
        self.assertEqual(reconstruct_source_text(res_long), text_long)
        self.assertLess(elapsed_long, 1.0)

        # 2) 大量相邻多行英文双引号（200 组）
        chunks = [f'"第{i}段\n第二行-{i}"' for i in range(200)]
        text_many = "、".join(chunks) + "，不要修改 R2。"
        t1 = time.perf_counter()
        res_many = extract_literal_spans(text_many)
        elapsed_many = time.perf_counter() - t1
        self.assertTrue(res_many.is_reliable)
        self.assertEqual(len(res_many.spans), 200)
        self.assertEqual(res_many.spans[0].inner, "第0段\n第二行-0")
        self.assertEqual(res_many.spans[-1].inner, "第199段\n第二行-199")
        self.assertIn("不要修改 R2", res_many.stripped_text)
        self.assertLess(elapsed_many, 1.0)

        # 3) 超长未闭合引号无回溯卡顿
        unclosed_long = '只给 C2 追加 "' + ("内容行\n" * 3000) + "不要修改 R2。"
        t2 = time.perf_counter()
        res_unclosed = extract_literal_spans(unclosed_long)
        elapsed_unclosed = time.perf_counter() - t2
        self.assertTrue(res_unclosed.has_ambiguity)
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res_unclosed.issue_codes)
        self.assertIn("不要修改 R2", res_unclosed.stripped_text)
        self.assertLess(elapsed_unclosed, 1.0)


class TestHistoricalSingleLineCompatibility(unittest.TestCase):
    """核对与 planning_guard._extract_literal_spans 的历史单行兼容性及 DEFECT-1/1B 覆盖。"""

    def test_parity_with_planning_guard_on_all_historical_non_defect1_fixture_cases(self):
        fixture = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
        checked = 0
        for group_name in (
            "group_a_positive",
            "group_b_negative",
            "group_c_boundaries",
            "separator_matrix_cases",
            "known_defects",
        ):
            for case in fixture[group_name]:
                if case["id"] in ("DEFECT-1", "DEFECT-1B"):
                    continue
                raw = case["user_task"].strip()
                block_text, block_start, block_end = planning_guard._extract_standalone_block(raw)
                masked = ((block_start, block_end),) if block_text is not None else ()
                legacy_spans = planning_guard._extract_literal_spans(raw, masked_ranges=masked)
                new_res = extract_literal_spans(raw, masked_ranges=masked)

                with self.subTest(case_id=case["id"]):
                    self.assertTrue(new_res.is_reliable)
                    self.assertEqual(len(new_res.spans), len(legacy_spans))
                    for new_sp, old_sp in zip(new_res.spans, legacy_spans):
                        self.assertEqual(
                            new_sp.to_legacy_dict(),
                            {
                                "start": old_sp.start,
                                "end": old_sp.end,
                                "raw": old_sp.raw,
                                "inner": old_sp.inner,
                                "kind": old_sp.kind,
                                "has_leading_space_before": old_sp.has_leading_space_before,
                            },
                        )
                        rebuilt = planning_guard.LiteralSpan(**new_sp.to_legacy_dict())
                        self.assertEqual(rebuilt.inner, old_sp.inner)
                        self.assertEqual(rebuilt.kind, old_sp.kind)
                checked += 1
        self.assertGreaterEqual(checked, 45)

    def test_defect_1_and_1b_fixture_cases_resolved_at_module_level(self):
        fixture = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
        defects = {d["id"]: d for d in fixture["known_defects"]}

        d1 = defects["DEFECT-1"]
        res1 = extract_literal_spans(d1["user_task"])
        self.assertTrue(res1.is_reliable)
        self.assertEqual(len(res1.spans), 1)
        self.assertEqual(res1.spans[0].inner, d1["specified_append_text"])
        self.assertTrue(res1.spans[0].is_multiline)
        self.assertIn("务必保留换行", res1.stripped_text)

        d1b = defects["DEFECT-1B"]
        res1b = extract_literal_spans(d1b["user_task"])
        self.assertTrue(res1b.is_reliable)
        self.assertEqual(len(res1b.spans), 1)
        self.assertEqual(res1b.spans[0].inner, d1b["specified_append_text"])
        self.assertTrue(res1b.spans[0].is_multiline)
        self.assertNotIn("不要修改封装", res1b.stripped_text)
        self.assertNotIn("暂停换料", res1b.stripped_text)
        self.assertIn("C2", res1b.stripped_text)

    def test_single_line_delimiters_backtick_single_quote_and_brackets_parity(self):
        samples = [
            "只给 C2 追加 `BG-012-R2`。",
            "只给 C2 追加 'Verified_OK'，不要修改 R2。",
            "只给 C2 末尾追加 [测试标签]。",
            "只给 C2 末尾追加 【复核通过】，保留原说明。",
            "只给 C2 的说明改为：【标签】请复核100nF。",  # 连续正文不切出独立六角括号
            "只给 C2 的说明改为：[标签]请复核100nF。",    # 连续正文不切出独立方括号
        ]
        for text in samples:
            with self.subTest(text=text):
                legacy = planning_guard._extract_literal_spans(text)
                new_res = extract_literal_spans(text)
                self.assertTrue(new_res.is_reliable)
                self.assertEqual(
                    [sp.to_legacy_dict() for sp in new_res.spans],
                    [
                        {
                            "start": s.start,
                            "end": s.end,
                            "raw": s.raw,
                            "inner": s.inner,
                            "kind": s.kind,
                            "has_leading_space_before": s.has_leading_space_before,
                        }
                        for s in legacy
                    ],
                )


class TestAsciiDoubleQuoteEscapeAndNestingPatch(unittest.TestCase):
    """专项补修测试：英文双引号内转义双引号与同类嵌套歧义的正反对照断言。"""

    def _assert_lossless(self, text, res):
        self.assertEqual(res.source_text, text)
        self.assertEqual(reconstruct_source_text(res), text)
        for sp in res.spans:
            self.assertEqual(text[sp.start : sp.end], sp.raw)
            self.assertEqual(text[sp.body_start : sp.body_end], sp.inner)
        for seg in res.external_segments:
            self.assertEqual(text[seg.start : seg.end], seg.text)

    def test_multiline_escaped_double_quote_isolates_r2_and_preserves_outer_ban(self):
        # 正例：跨行英文双引号内含反斜杠转义双引号，逐字保留正文且 R2 绝不泄漏至外部指令区
        text_inside = '追加"第一行\n型号\\"R2\\"，不要换料"，禁止改U2'
        res_in = extract_literal_spans(text_inside)
        self._assert_lossless(text_inside, res_in)
        self.assertTrue(res_in.is_reliable)
        self.assertEqual(res_in.issue_codes, ())
        self.assertEqual(len(res_in.spans), 1)
        sp = res_in.spans[0]
        self.assertTrue(sp.is_multiline)
        self.assertEqual(sp.inner, '第一行\n型号\\"R2\\"，不要换料')
        self.assertEqual(res_in.external_text, "追加，禁止改U2")
        self.assertNotIn("R2", res_in.external_text)
        self.assertNotIn("R2", res_in.stripped_text)
        self.assertNotIn("不要换料", res_in.stripped_text)
        self.assertIn("禁止改U2", res_in.stripped_text)

        # 成对对照：同一受保护位号 R2 置于引号外时必须完整暴露为外部操作指令
        text_outside = '追加"第一行\n型号\\"C10\\"，说明完毕"，禁止改R2'
        res_out = extract_literal_spans(text_outside)
        self._assert_lossless(text_outside, res_out)
        self.assertTrue(res_out.is_reliable)
        self.assertEqual(len(res_out.spans), 1)
        self.assertEqual(res_out.spans[0].inner, '第一行\n型号\\"C10\\"，说明完毕')
        self.assertEqual(res_out.external_text, "追加，禁止改R2")
        self.assertIn("禁止改R2", res_out.stripped_text)
        self.assertNotIn("C10", res_out.stripped_text)

    def test_single_line_escaped_quotes_even_and_odd_backslashes_and_unclosed(self):
        # 单行转义双引号：正文内“不要修改R2”隔离，不泄漏至外部
        text_single = '追加"第一行\\"不要修改R2\\"第二行"'
        res_single = extract_literal_spans(text_single)
        self._assert_lossless(text_single, res_single)
        self.assertTrue(res_single.is_reliable)
        self.assertEqual(len(res_single.spans), 1)
        self.assertEqual(res_single.spans[0].inner, '第一行\\"不要修改R2\\"第二行')
        self.assertEqual(res_single.external_text, "追加")
        self.assertNotIn("R2", res_single.stripped_text)

        # 偶数个反斜杠（\\\\"）表示转义反斜杠 + 真实右引号，正常闭合
        text_even_bs = '追加"第一行\n路径 C:\\\\dir\\\\"，禁止改U2'
        res_even = extract_literal_spans(text_even_bs)
        self._assert_lossless(text_even_bs, res_even)
        self.assertTrue(res_even.is_reliable)
        self.assertEqual(res_even.spans[0].inner, '第一行\n路径 C:\\\\dir\\\\')
        self.assertEqual(res_even.external_text, "追加，禁止改U2")

        # 奇数个反斜杠（\\\\\\"）仍视为转义引号，不错误切分
        text_triple_bs = '追加"第一行\n含\\\\\\"R2\\\\\\"标注"，禁止改U2'
        res_triple = extract_literal_spans(text_triple_bs)
        self._assert_lossless(text_triple_bs, res_triple)
        self.assertTrue(res_triple.is_reliable)
        self.assertEqual(res_triple.spans[0].inner, '第一行\n含\\\\\\"R2\\\\\\"标注')
        self.assertNotIn("R2", res_triple.external_text)
        self.assertEqual(res_triple.external_text, "追加，禁止改U2")

        # 含转义引号但外层未闭合：显式报 unclosed_quote，外部指令保留
        text_unclosed = '追加"第一行\n型号\\"R2\\"未闭合\n禁止改U2'
        res_unclosed = extract_literal_spans(text_unclosed)
        self._assert_lossless(text_unclosed, res_unclosed)
        self.assertFalse(res_unclosed.is_reliable)
        self.assertEqual(res_unclosed.spans, ())
        self.assertIn(ISSUE_UNCLOSED_QUOTE, res_unclosed.issue_codes)
        self.assertIn("禁止改U2", res_unclosed.stripped_text)

    def test_adjacent_multiline_ascii_quotes_with_escaped_inner_quotes(self):
        text = '对比 "第一行\n型号\\"R2\\"" 和 "第三行\n型号\\"R3\\""，禁止改U2'
        res = extract_literal_spans(text)
        self._assert_lossless(text, res)
        self.assertTrue(res.is_reliable)
        self.assertEqual(
            [sp.inner for sp in res.spans],
            ['第一行\n型号\\"R2\\"', '第三行\n型号\\"R3\\"'],
        )
        self.assertEqual(res.external_text, "对比  和 ，禁止改U2")
        self.assertNotIn("R2", res.stripped_text)
        self.assertNotIn("R3", res.stripped_text)
        self.assertIn("禁止改U2", res.stripped_text)

    def test_unescaped_nested_ascii_double_quotes_must_be_unreliable_not_silent_leak(self):
        ambiguous_cases = [
            '追加"第一行\n型号"R2"，不要换料"，禁止改U2',
            '追加"第一行\n型号"R2 100nF"，不要换料"，禁止改U2',
            '追加"型号"R2"\n第二行，不要换料"，禁止改U2',
            '追加"型号 "R2"\n第二行，不要换料"，禁止改U2',
            '追加"第一行\n型号"R2"和"R3"，不要换料"，禁止改U2',
            '追加"第一行\n型号 "R2" 和 "R3"，不要换料"，禁止改U2',
            '追加"外"不要改R2"内"',
        ]
        for text in ambiguous_cases:
            with self.subTest(text=text):
                res = extract_literal_spans(text)
                self._assert_lossless(text, res)
                self.assertFalse(res.is_reliable)
                self.assertTrue(res.has_ambiguity)
                self.assertIn(ISSUE_NESTED_QUOTE_AMBIGUITY, res.issue_codes)
                self.assertEqual(res.spans, ())

    def test_legitimate_adjacent_quotes_and_external_prohibitions_remain_reliable(self):
        reliable_cases = [
            ('追加“第一行\n第二行”后不要修改R2', ['第一行\n第二行'], '追加后不要修改R2'),
            ('追加“第一行\n第二行”\n请勿修改R2', ['第一行\n第二行'], '追加\n请勿修改R2'),
            ('追加“第一行\n第二行”\n请勿修改R2，保留“旧值”', ['第一行\n第二行', '旧值'], '追加\n请勿修改R2，保留'),
            ('追加“外”不要改R2“内”', ['外', '内'], '追加不要改R2'),
            ('追加"第一行\n第二行"后不要修改R2', ['第一行\n第二行'], '追加后不要修改R2'),
            ('追加"第一行\n第二行"\n请勿修改R2，保留"旧值"', ['第一行\n第二行', '旧值'], '追加\n请勿修改R2，保留'),
            ('追加"第一行\n第二行"后不要修改R2，保留"旧值"', ['第一行\n第二行', '旧值'], '追加后不要修改R2，保留'),
            ('把 C2 原说明"原说明;"后面追加" / 新备注"。', ['原说明;', ' / 新备注'], '把 C2 原说明后面追加。'),
            ('对比"A1\nA2"和"B1\nB2"，不要修改R2', ['A1\nA2', 'B1\nB2'], '对比和，不要修改R2'),
            ('比较 "A1\nA2""B1\nB2"，不要修改R2', ['A1\nA2', 'B1\nB2'], '比较 ，不要修改R2'),
        ]
        for text, expected_inners, expected_external in reliable_cases:
            with self.subTest(text=text):
                res = extract_literal_spans(text)
                self._assert_lossless(text, res)
                self.assertTrue(res.is_reliable)
                self.assertEqual([sp.inner for sp in res.spans], expected_inners)
                self.assertEqual(res.external_text, expected_external)

    def test_codex_25_positive_matrix_all_reliable_and_isolated(self):
        checked = 0
        for open_q, close_q in ("“”", "‘’", "「」", "『』", '""'):
            for body in (
                "一\n二",
                " 一\r\n暂停换料 R2  ",
                "A\n\nB",
                "第一行\n不要修改封装，暂停换料",
                "A\n[BG-012]",
            ):
                text = f"追加{open_q}{body}{close_q}，禁止修改R3"
                with self.subTest(pair=open_q + close_q, body=body):
                    res = extract_literal_spans(text)
                    self._assert_lossless(text, res)
                    self.assertTrue(res.is_reliable)
                    self.assertEqual(len(res.spans), 1)
                    self.assertEqual(res.spans[0].inner, body)
                    self.assertEqual(res.external_text, "追加，禁止修改R3")
                    self.assertNotIn("R2", res.external_text)
                checked += 1
        self.assertEqual(checked, 25)


if __name__ == "__main__":
    unittest.main()
