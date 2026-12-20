"""已有空白 Description 属性首次填写的离线正例与负例回归测试。

覆盖：
- 8 类正例（空原值追加/替换、混合文本、保留前后空格与换行、原有非空追加、库继承非空值、桌面展示与全量高亮、契约冻结与重推导）；
- 19 类负例（属性缺失、重复、None、缺 value 键、纯空白原值、原生读回失败、原生缺字段、双源不一致、缺原生证据、空/纯空白目标、确认后原值或属性变化、篡改计划/契约/证据、空原值用于 Value、模型夹带其他字段、目标未写入、额外改动其他器件、U4 兼容负例）。
"""

import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "核心工具") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "核心工具"))

from boardguard.adapters.easyeda import execute_whitelisted_edit  # noqa: E402
from boardguard.core.contract import (  # noqa: E402
    EDIT_MODE_APPEND,
    EDIT_MODE_REPLACE,
    build_plan,
    canonical_sha256,
    derive_contract_from_plan,
    freeze_contract,
    verify_frozen_contract,
)
from boardguard.core.errors import BoardGuardError  # noqa: E402
from boardguard.core.project import compute_manifest, get_component_attribute  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp  # noqa: E402
from boardguard.workflow.desktop_actions import format_verification_result_text  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from boardguard.workflow.review import _validate_rule_file, format_standalone_review_result  # noqa: E402
from boardguard.workflow.session import (  # noqa: E402
    confirm_plan_step,
    create_plan_step,
    execute_and_verify_step,
    find_component_step,
    get_attribute_step,
    init_task,
)
from tests.test_phase_a_unit import _make_verified_cli_sentinel, _rec  # noqa: E402
from tests.test_phase_b_plan import FakeModelClient, _tool_response as _tool_call_response  # noqa: E402
from 独立验收 import judge, read_contract, target_presentation_change  # noqa: E402


_MISSING = object()


def _create_project(
    root: Path,
    *,
    r2_desc_value="",
    r2_desc_attr_id="attr-r2-desc",
    omit_r2_desc=False,
    duplicate_r2_desc=False,
    r1_desc_value="已有非空说明",
    r2_extra_attr_fields=None,
):
    root.mkdir(parents=True, exist_ok=True)
    sheet1 = "sheet-uuid-0001"
    index = {
        "profile": {
            "boards": {"board-1": {}},
            "sheets": {sheet1: {"version": "1", "updateTime": 1}},
            "schematics": {"sch-1": {"version": "1", "updateTime": 1}},
            "pcbs": {"pcb-1": {}},
        }
    }
    (root / "demo.eprj3").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    sch_dir = root / "sch" / "Schematic1"
    sch_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": sheet1, "updateTime": 1, "version": "1"}),
        _rec({"type": "COMPONENT", "ticket": 2, "id": "comp-r1"}, {"x": 100, "y": 100}),
        _rec({"type": "ATTR", "ticket": 3, "id": "attr-r1-ref"}, {"parentId": "comp-r1", "key": "Designator", "value": "R1"}),
        _rec({"type": "ATTR", "ticket": 4, "id": "attr-r1-val"}, {"parentId": "comp-r1", "key": "Value", "value": "10kΩ"}),
        _rec(
            {"type": "ATTR", "ticket": 5, "id": "attr-r1-desc"},
            {
                "parentId": "comp-r1",
                "key": "Description",
                "value": r1_desc_value,
                "x": None,
                "y": None,
                "rotation": None,
                "keyVisible": None,
                "valueVisible": None,
                "zIndex": 12,
            },
        ),
        _rec({"type": "COMPONENT", "ticket": 6, "id": "comp-r2"}, {"x": 300, "y": 100}),
        _rec({"type": "ATTR", "ticket": 7, "id": "attr-r2-ref"}, {"parentId": "comp-r2", "key": "Designator", "value": "R2"}),
        _rec({"type": "ATTR", "ticket": 8, "id": "attr-r2-val"}, {"parentId": "comp-r2", "key": "Value", "value": "4.7kΩ"}),
    ]
    if not omit_r2_desc:
        desc_body = {
            "parentId": "comp-r2",
            "key": "Description",
            "x": None,
            "y": None,
            "rotation": None,
            "keyVisible": None,
            "valueVisible": None,
            "zIndex": 31,
        }
        if r2_desc_value is not _MISSING:
            desc_body["value"] = r2_desc_value
        if r2_extra_attr_fields:
            desc_body.update(r2_extra_attr_fields)
        lines.append(_rec({"type": "ATTR", "ticket": 9, "id": r2_desc_attr_id}, desc_body))
    if duplicate_r2_desc:
        lines.append(
            _rec(
                {"type": "ATTR", "ticket": 10, "id": "attr-r2-desc-dup"},
                {
                    "parentId": "comp-r2",
                    "key": "Description",
                    "value": "",
                    "x": None,
                    "y": None,
                    "rotation": None,
                    "keyVisible": None,
                    "valueVisible": None,
                    "zIndex": 32,
                },
            )
        )
    (sch_dir / "P1.esch2").write_text("".join(lines), encoding="utf-8")
    pcb_dir = root / "pcb"
    pcb_dir.mkdir(parents=True, exist_ok=True)
    (pcb_dir / "PCB1.epcb2").write_text("pcb-placeholder\n", encoding="utf-8")
    return root


def _make_probe(r2_desc="", *, r1_desc="已有非空说明", r1_val="10kΩ", r2_val="4.7kΩ", omit_r2_desc=False):
    r2_props = {"Designator": "R2", "Value": r2_val}
    if not omit_r2_desc:
        r2_props["Description"] = r2_desc
    return {
        "document": {"uuid": "sheet-uuid-0001", "documentType": 1},
        "netlist": {
            "components": {
                "uid-r1": {
                    "props": {"Designator": "R1", "Value": r1_val, "Description": r1_desc},
                    "pinInfoMap": {"1": {"net": "VCC"}, "2": {"net": "N1"}},
                },
                "uid-r2": {
                    "props": r2_props,
                    "pinInfoMap": {"1": {"net": "N1"}, "2": {"net": "GND"}},
                },
            }
        },
        "drc": [],
    }


def _update_attr_in_project(
    project: Path,
    attr_id: str,
    new_value,
    *,
    ticket: int = 20,
    z_index: int = 29,
    remove_value_key: bool = False,
    parent_id: str = "comp-r2",
    extra_fields=None,
):
    sch = project / "sch" / "Schematic1" / "P1.esch2"
    body = {
        "parentId": parent_id,
        "key": "Description",
        "x": None,
        "y": None,
        "rotation": None,
        "keyVisible": None,
        "valueVisible": None,
        "zIndex": z_index,
    }
    if not remove_value_key:
        body["value"] = new_value
    if extra_fields:
        body.update(extra_fields)
    with sch.open("a", encoding="utf-8") as handle:
        handle.write(_rec({"type": "ATTR", "ticket": ticket, "id": attr_id}, body))


def _delete_attr_in_project(project: Path, attr_id: str, *, ticket: int = 20):
    sch = project / "sch" / "Schematic1" / "P1.esch2"
    meta = json.dumps({"type": "ATTR", "ticket": ticket, "id": attr_id}, ensure_ascii=False, separators=(",", ":"))
    with sch.open("a", encoding="utf-8") as handle:
        handle.write(f"{meta}||\n")


def _prepare_confirmed_empty_task(tmp_dir: Path, *, mode=EDIT_MODE_APPEND, text="【BoardGuard 首次填写验收】请复核。"):
    project = _create_project(tmp_dir / "proj", r2_desc_value="")
    task_dir = tmp_dir / "task"
    sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
    init_task(project, "首次填写 R2 说明", model_id="unit-test", task_dir=task_dir, cli=str(sentinel))
    q1 = find_component_step(task_dir, "R2")["result"]
    probe = _make_probe(r2_desc="")
    with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=probe):
        q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)["result"]
    if mode == EDIT_MODE_APPEND:
        plan = create_plan_step(task_dir, append_text=text)["plan"]
    else:
        plan = create_plan_step(task_dir, new_value=text)["plan"]
    confirmed = confirm_plan_step(task_dir, confirmed_by="unit_test", expected_plan_sha256=plan["plan_sha256"])
    return project, task_dir, sentinel, flag, q1, q2, plan, confirmed


class EmptyDescriptionFirstFillTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # 正例 1~6, 8: 明确空原值追加/替换、混合文本、保留空格换行、非空追加、库继承非空值、契约冻结与重推导
    # ------------------------------------------------------------------
    def test_positive_empty_append_replace_mixed_and_whitespace_preserved(self):
        cases = [
            ("append_normal", EDIT_MODE_APPEND, "【BoardGuard 首次填写验收】请复核该器件的物料信息。"),
            ("replace_normal", EDIT_MODE_REPLACE, "【BoardGuard 首次填写验收】Rev.2 / 4.7kΩ±1% - 核对封装 0603!"),
            ("append_preserve_spaces_newline", EDIT_MODE_APPEND, "  前导空格\n第二行内容  "),
            ("replace_preserve_spaces_newline", EDIT_MODE_REPLACE, "\n  首行带缩进\n尾随空格  "),
        ]
        for label, mode, text in cases:
            with self.subTest(case=label), TemporaryDirectory(prefix=f"BoardGuard-pos-{label}-") as tmp:
                tmp_dir = Path(tmp)
                project, task_dir, _, _, _, q2, plan, confirmed = _prepare_confirmed_empty_task(
                    tmp_dir, mode=mode, text=text
                )
                # 原值必须真实保存为 ""，严禁界面提示词进入数据
                self.assertEqual(q2["source_has_value_key"], True)
                self.assertEqual(q2["source_value"], "")
                self.assertEqual(q2["native_field_present"], True)
                self.assertEqual(q2["native_value"], "")
                self.assertEqual(q2["current_value"], "")
                self.assertEqual(plan["target"]["current_value"], "")
                self.assertEqual(plan["target"]["new_value"], text)
                self.assertEqual(plan["target"]["edit_mode"], mode)
                if mode == EDIT_MODE_APPEND:
                    self.assertEqual(plan["target"]["append_text"], text)

                contract = confirmed["contract"]
                self.assertEqual(contract, {"version": 1, "designator": "R2", "field": "Description", "before": "", "after": text})
                # V1 独立验收器 read_contract 可解析并重推导核验通过
                parsed_contract = read_contract((task_dir / "04_contract.json").read_bytes())
                self.assertEqual(parsed_contract, contract)
                self.assertEqual(derive_contract_from_plan(plan), contract)
                verified_contract, _ = verify_frozen_contract(
                    plan, confirmed["confirmation"], contract, compute_manifest(project)
                )
                self.assertEqual(verified_contract, contract)

                # 构造合规候选并用独立验收器 judge 判定 PASS
                candidate = tmp_dir / "candidate"
                shutil.copytree(project, candidate)
                _update_attr_in_project(candidate, "attr-r2-desc", text, ticket=25, z_index=29)
                verdict = judge(
                    project,
                    candidate,
                    (_make_probe(r2_desc=""), _make_probe(r2_desc=text)),
                    (compute_manifest(project), compute_manifest(candidate)),
                    contract,
                )
                self.assertEqual(verdict["status"], "PASS")
                self.assertEqual(verdict["findings"], [])
                self.assertEqual(verdict["target"]["before"], "")
                self.assertEqual(verdict["target"]["expected"], text)
                self.assertEqual(verdict["target"]["actual"], text)
                self.assertEqual(verdict["target_save_metadata"], {"zIndex": [31, 29]})

    def test_positive_existing_nonempty_append_and_inherited_library_value_preserved(self):
        with TemporaryDirectory(prefix="BoardGuard-pos-nonempty-inherit-") as tmp:
            tmp_dir = Path(tmp)
            # 1. 原有非空 Description 继续正常追加
            proj_nonempty = _create_project(tmp_dir / "proj-nonempty", r2_desc_value="已有说明")
            task1 = tmp_dir / "task1"
            init_task(proj_nonempty, "追加备注", task_dir=task1, cli=sys.executable)
            q1 = find_component_step(task1, "R2")["result"]
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc="已有说明")):
                get_attribute_step(task1, q1["component_id"], "Description", use_eda_probe=True)
            plan1 = create_plan_step(task1, append_text=" [续写]")["plan"]
            self.assertEqual(plan1["target"]["current_value"], "已有说明")
            self.assertEqual(plan1["target"]["new_value"], "已有说明 [续写]")

            # 2. 情况 F：源文件实例值为 "" 或 None，但嘉立创原生读回库继承非空值 -> 走原有非空规则
            for src_val in ("", None):
                with self.subTest(source_value=src_val):
                    proj_inh = _create_project(tmp_dir / f"proj-inh-{src_val}", r2_desc_value=src_val)
                    task2 = tmp_dir / f"task-inh-{src_val}"
                    init_task(proj_inh, "在继承说明末尾追加备注", task_dir=task2, cli=sys.executable)
                    q1_i = find_component_step(task2, "R2")["result"]
                    inherited = "器件库继承说明:4.7kΩ"
                    with mock.patch(
                        "boardguard.workflow.session.read_schematic_probe",
                        return_value=_make_probe(r2_desc=inherited),
                    ):
                        q2_i = get_attribute_step(task2, q1_i["component_id"], "Description", use_eda_probe=True)["result"]
                    self.assertEqual(q2_i["current_value"], inherited)
                    plan2 = create_plan_step(task2, append_text=" [复核]")["plan"]
                    self.assertEqual(plan2["target"]["current_value"], inherited)
                    self.assertEqual(plan2["target"]["new_value"], inherited + " [复核]")
                    contract2, conf2 = freeze_contract(plan2, compute_manifest(proj_inh), confirmed_by="unit_test")
                    self.assertEqual(contract2["before"], inherited)
                    cand_inh = tmp_dir / f"cand-inh-{src_val}"
                    shutil.copytree(proj_inh, cand_inh)
                    _update_attr_in_project(cand_inh, "attr-r2-desc", inherited + " [复核]", ticket=25, z_index=29)
                    verdict2 = judge(
                        proj_inh,
                        cand_inh,
                        (_make_probe(r2_desc=inherited), _make_probe(r2_desc=inherited + " [复核]")),
                        (compute_manifest(proj_inh), compute_manifest(cand_inh)),
                        contract2,
                    )
                    self.assertEqual(verdict2["status"], "PASS")
                    self.assertEqual(conf2["frozen_target"]["current_value"], inherited)

    # ------------------------------------------------------------------
    # 正例 7: 桌面端正确显示空原值提示、高亮全部新增内容，且真实数据保持严格 ""
    # ------------------------------------------------------------------
    def test_positive_desktop_renders_empty_old_value_hint_and_highlights_all_appended_text(self):
        with TemporaryDirectory(prefix="BoardGuard-pos-desktop-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_project(tmp_dir / "proj", r2_desc_value="")
            task_dir = tmp_dir / "desktop-task"
            fill_text = "【BoardGuard 首次填写验收】请复核该器件的物料信息。"

            def _fake_planner(**kwargs):
                client = FakeModelClient(
                    [
                        _tool_call_response("c1", "find_component", {"designator": "R2"}),
                        _tool_call_response("c2", "get_attribute", {"component_id": "comp-r2", "field": "Description"}),
                        _tool_call_response("c3", "propose_description_append", {"suffix": fill_text}),
                    ]
                )
                with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc="")):
                    return run_desktop_planning(
                        project_input=kwargs["project_input"],
                        user_task=kwargs["user_task"],
                        edit_mode=kwargs["edit_mode"],
                        model_client=client,
                        cli=sys.executable,
                        task_dir=task_dir,
                        use_eda_probe=True,
                        on_progress=kwargs.get("on_progress"),
                    )

            root = tk.Tk()
            root.withdraw()
            try:
                app = BoardGuardDesktopApp(
                    root,
                    initial_project=str(project / "demo.eprj3"),
                    initial_task=f"请首次填写 R2 说明为“{fill_text}”。",
                    planner_fn=_fake_planner,
                    env={},
                )
                self.assertTrue(app.start_planning())
                deadline = time.time() + 10.0
                while app._running and time.time() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update_idletasks()
                root.update()

                self.assertEqual(app.plan_status_var.get(), "等待确认")
                self.assertIn("原说明为空", app.old_value_text.get("1.0", "end-1c"))
                self.assertIn("首次填写", app.plan_mode_var.get())
                self.assertIn("首次填写", app.progress_detail_var.get())
                self.assertIn("首次填写", app.result_text.get("1.0", "end-1c"))
                self.assertEqual(app.new_value_text.get("1.0", "end-1c"), fill_text)

                hl_ranges = app.new_value_text.tag_ranges("appended_highlight")
                self.assertEqual(len(hl_ranges), 2)
                self.assertEqual(app.new_value_text.get(hl_ranges[0], hl_ranges[1]), fill_text)
                self.assertEqual(str(app.confirm_btn.cget("state")), "normal")

                # 确认落盘计划中的 current_value 严格为 ""，不含界面提示文案
                saved_plan = json.loads((task_dir / "03_plan.json").read_text(encoding="utf-8"))
                self.assertEqual(saved_plan["target"]["current_value"], "")
                self.assertEqual(saved_plan["target"]["new_value"], fill_text)
            finally:
                if root.winfo_exists():
                    root.destroy()

    # ------------------------------------------------------------------
    # 负例 1~8: 查询与属性状态边界（缺失、重复、None、缺 value 键、纯空白、读回失败、原生缺字段、双源不一致）
    # ------------------------------------------------------------------
    def test_negative_attribute_states_and_probe_boundaries(self):
        with TemporaryDirectory(prefix="BoardGuard-neg-attr-") as tmp:
            tmp_dir = Path(tmp)

            # 1. Description 属性缺失
            p_missing = _create_project(tmp_dir / "p-missing", omit_r2_desc=True)
            with self.assertRaises(BoardGuardError) as ctx:
                get_component_attribute(p_missing, "comp-r2", "Description", probe=_make_probe(omit_r2_desc=True))
            self.assertEqual(ctx.exception.code, "FIELD_MISSING")

            # 2. Description 属性记录重复
            p_dup = _create_project(tmp_dir / "p-dup", duplicate_r2_desc=True)
            with self.assertRaises(BoardGuardError) as ctx:
                get_component_attribute(p_dup, "comp-r2", "Description", probe=_make_probe(r2_desc=""))
            self.assertEqual(ctx.exception.code, "AMBIGUOUS_FIELD")

            # 3. 属性值为 None（无论原生返回 None 还是 ""，均禁止当作已证实空字符串）
            p_null = _create_project(tmp_dir / "p-null", r2_desc_value=None)
            for native_val in (None, ""):
                with self.subTest(case="null_value", native_val=native_val):
                    t_dir = tmp_dir / f"task-null-{native_val}"
                    init_task(p_null, "首次填写 R2", task_dir=t_dir, cli=sys.executable)
                    q1 = find_component_step(t_dir, "R2")["result"]
                    with mock.patch(
                        "boardguard.workflow.session.read_schematic_probe",
                        return_value=_make_probe(r2_desc=native_val),
                    ):
                        q2 = get_attribute_step(t_dir, q1["component_id"], "Description", use_eda_probe=True)["result"]
                    self.assertIsNone(q2["current_value"])
                    with self.assertRaises(BoardGuardError) as ctx:
                        create_plan_step(t_dir, append_text="合法内容")
                    self.assertEqual(ctx.exception.code, "NULL_CURRENT_VALUE")
                    self.assertFalse((t_dir / "03_plan.json").exists())

            # 4. 源记录缺少 value 键（即使原生返回 ""，也必须拦截）
            p_nokey = _create_project(tmp_dir / "p-nokey", r2_desc_value=_MISSING)
            t_nokey = tmp_dir / "task-nokey"
            init_task(p_nokey, "首次填写 R2", task_dir=t_nokey, cli=sys.executable)
            q1 = find_component_step(t_nokey, "R2")["result"]
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc="")):
                q2 = get_attribute_step(t_nokey, q1["component_id"], "Description", use_eda_probe=True)["result"]
            self.assertFalse(q2["source_has_value_key"])
            self.assertIsNone(q2["current_value"])
            with self.assertRaises(BoardGuardError) as ctx:
                create_plan_step(t_nokey, append_text="合法内容")
            self.assertEqual(ctx.exception.code, "MISSING_ATTRIBUTE_VALUE_KEY")
            self.assertFalse((t_nokey / "03_plan.json").exists())

            # 5. 原值仅包含空白字符（空格、制表符、换行）
            for idx, ws in enumerate((" ", "\t", "\n", " \t\r\n ")):
                with self.subTest(case="whitespace_only", ws=repr(ws)):
                    p_ws = _create_project(tmp_dir / f"p-ws-{idx}", r2_desc_value=ws)
                    t_ws = tmp_dir / f"task-ws-{idx}"
                    init_task(p_ws, "首次填写 R2", task_dir=t_ws, cli=sys.executable)
                    q1 = find_component_step(t_ws, "R2")["result"]
                    with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc=ws)):
                        get_attribute_step(t_ws, q1["component_id"], "Description", use_eda_probe=True)
                    with self.assertRaises(BoardGuardError) as ctx:
                        create_plan_step(t_ws, append_text="合法内容")
                    self.assertEqual(ctx.exception.code, "WHITESPACE_ONLY_CURRENT_VALUE")
                    self.assertFalse((t_ws / "03_plan.json").exists())
                    with self.assertRaises(ValueError):
                        read_contract(
                            json.dumps(
                                {"version": 1, "designator": "R2", "field": "Description", "before": ws, "after": "合法内容"}
                            ).encode("utf-8")
                        )

            # 6. 嘉立创原生读回失败
            p_empty = _create_project(tmp_dir / "p-probe-fail", r2_desc_value="")
            t_pf = tmp_dir / "task-probe-fail"
            init_task(p_empty, "首次填写 R2", task_dir=t_pf)
            q1 = find_component_step(t_pf, "R2")["result"]
            with (
                mock.patch("boardguard.workflow.session.resolve_cli", return_value="fake-cli"),
                mock.patch(
                    "boardguard.workflow.session.read_schematic_probe",
                    side_effect=BoardGuardError("EDA_READ_FAILED", "模拟嘉立创读回失败", exit_code=2),
                ),
            ):
                with self.assertRaises(BoardGuardError) as ctx:
                    get_attribute_step(t_pf, q1["component_id"], "Description", use_eda_probe=True)
            self.assertEqual(ctx.exception.code, "EDA_READ_FAILED")
            self.assertFalse((t_pf / "02_get_attribute.json").exists())

            # 7. 原生网表中缺少 Description 字段
            with self.assertRaises(BoardGuardError) as ctx:
                get_component_attribute(p_empty, "comp-r2", "Description", probe=_make_probe(omit_r2_desc=True))
            self.assertEqual(ctx.exception.code, "NATIVE_FIELD_MISSING")

            # 8. 源文件和原生读回不可解释的不一致
            mismatch_cases = [
                ("src_nonempty_native_other", "旧值A", "旧值B"),
                ("src_nonempty_native_empty", "旧值A", ""),
                ("src_nonempty_native_null", "旧值A", None),
                ("src_empty_native_null", "", None),
                ("src_empty_native_whitespace", "", "   "),
                ("src_whitespace_native_empty", "   ", ""),
            ]
            for label, src_v, nat_v in mismatch_cases:
                with self.subTest(case=label):
                    p_mm = _create_project(tmp_dir / f"p-mm-{label}", r2_desc_value=src_v)
                    with self.assertRaises(BoardGuardError) as ctx:
                        get_component_attribute(p_mm, "comp-r2", "Description", probe=_make_probe(r2_desc=nat_v))
                    self.assertEqual(ctx.exception.code, "VALUE_MISMATCH")

    # ------------------------------------------------------------------
    # 负例 9~11, 15~16: 缺原生证据、空/纯空白目标、空原值用于 Value、模型夹带其他字段
    # ------------------------------------------------------------------
    def test_negative_plan_contract_value_field_and_model_tool_gates(self):
        with TemporaryDirectory(prefix="BoardGuard-neg-plan-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_project(tmp_dir / "proj", r2_desc_value="")

            # 9. 仅使用源文件查询（use_eda_probe=False），缺少空值所需的原生证据 -> 禁止生成计划
            t_src_only = tmp_dir / "task-source-only"
            init_task(project, "首次填写 R2", task_dir=t_src_only)
            q1 = find_component_step(t_src_only, "R2")["result"]
            q2_src = get_attribute_step(t_src_only, q1["component_id"], "Description", use_eda_probe=False)["result"]
            self.assertEqual(q2_src["value_source"], "schematic_source_only")
            with self.assertRaises(BoardGuardError) as ctx:
                create_plan_step(t_src_only, append_text="合法内容")
            self.assertEqual(ctx.exception.code, "MISSING_NATIVE_EMPTY_EVIDENCE")
            self.assertFalse((t_src_only / "03_plan.json").exists())

            # 10 & 11. 目标内容为空或仅包含空白字符（追加模式、替换模式与独立验收契约均拦截）
            t_ok = tmp_dir / "task-bad-target"
            init_task(project, "首次填写 R2", task_dir=t_ok, cli=sys.executable)
            q1_ok = find_component_step(t_ok, "R2")["result"]
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc="")):
                get_attribute_step(t_ok, q1_ok["component_id"], "Description", use_eda_probe=True)
            for bad_target in ("", "   ", "\t\n"):
                with self.subTest(mode="append", target=repr(bad_target)):
                    with self.assertRaises(BoardGuardError) as ctx:
                        create_plan_step(t_ok, append_text=bad_target)
                    self.assertEqual(ctx.exception.code, "INVALID_APPEND_TEXT")
                with self.subTest(mode="replace", target=repr(bad_target)):
                    with self.assertRaises(BoardGuardError) as ctx:
                        create_plan_step(t_ok, new_value=bad_target)
                    self.assertEqual(ctx.exception.code, "INVALID_NEW_VALUE")
                with self.subTest(mode="contract", target=repr(bad_target)):
                    with self.assertRaises(ValueError):
                        read_contract(
                            json.dumps(
                                {"version": 1, "designator": "R2", "field": "Description", "before": "", "after": bad_target}
                            ).encode("utf-8")
                        )

            # 15. 空原值规则尝试用于 Value 字段 -> 严格拒绝（不得放宽 Value 规则）
            with self.assertRaises(ValueError):
                read_contract(
                    json.dumps({"version": 1, "designator": "R2", "field": "Value", "before": "", "after": "10kΩ"}).encode("utf-8")
                )
            with self.assertRaises(BoardGuardError) as ctx:
                build_plan(
                    user_task="改 Value",
                    baseline_manifest=compute_manifest(project),
                    query1_result=q1_ok,
                    query2_result={
                        "designator": "R2",
                        "component_id": "comp-r2",
                        "field": "Value",
                        "current_value": "",
                        "source_has_value_key": True,
                        "source_value": "",
                        "native_field_present": True,
                        "native_value": "",
                        "value_source": "easyeda_native_and_source",
                    },
                    new_value="10kΩ",
                )
            self.assertEqual(ctx.exception.code, "UNSUPPORTED_WRITE_FIELD")

            # 16. 模型试图通过追加操作夹带其他字段或调用替换工具 -> 拒绝且无计划、无写入
            bad_model_calls = [
                ("extra_field_key", "propose_description_append", {"suffix": "正常文本", "field": "Value"}),
                ("extra_new_value", "propose_description_append", {"suffix": "正常文本", "new_value": "覆盖"}),
                ("wrong_replace_tool", "propose_description", {"new_value": "覆盖"}),
            ]
            for label, tool_name, tool_args in bad_model_calls:
                with self.subTest(case=label):
                    client = FakeModelClient(
                        [
                            _tool_call_response("c1", "find_component", {"designator": "R2"}),
                            _tool_call_response("c2", "get_attribute", {"component_id": "comp-r2", "field": "Description"}),
                            _tool_call_response("c3", tool_name, tool_args),
                        ]
                    )
                    t_model = tmp_dir / f"task-model-{label}"
                    with (
                        mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc="")),
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            run_desktop_planning(
                                project,
                                "首次填写 R2 说明",
                                edit_mode=EDIT_MODE_APPEND,
                                model_client=client,
                                cli=sys.executable,
                                task_dir=t_model,
                                use_eda_probe=True,
                            )
                    self.assertIn(ctx.exception.code, ("INVALID_TOOL_ARGUMENTS", "UNEXPECTED_TOOL_NAME"))
                    self.assertFalse((t_model / "03_plan.json").exists())
                    mock_write.assert_not_called()

    # ------------------------------------------------------------------
    # 负例 12~14: 确认后原值变化、属性删除/替换、计划/契约/证据篡改 -> 必须在写入前拦截且 0 次嘉立创写入
    # ------------------------------------------------------------------
    def test_negative_post_confirmation_mutations_and_tampering_blocked_before_write(self):
        # 12. 确认后原值变化（execute_and_verify_step 拦截 + execute_whitelisted_edit 直接拦截）
        with TemporaryDirectory(prefix="BoardGuard-neg-postconfirm-val-") as tmp:
            tmp_dir = Path(tmp)
            project, task_dir, sentinel, flag, _, _, plan, _ = _prepare_confirmed_empty_task(tmp_dir)
            _update_attr_in_project(project, "attr-r2-desc", "中途被人改写", ticket=30)
            with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write:
                with self.assertRaises(BoardGuardError) as ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx.exception.code, "BASELINE_CHANGED")
            self.assertFalse(flag.exists())
            mock_write.assert_not_called()

            # 直接对受控执行器传入被改写/为 None/缺 value 键的副本 -> 同样在写入前拦截
            for label, mutator in (
                ("changed_value", lambda p: _update_attr_in_project(p, "attr-r2-desc", "非空", ticket=31)),
                ("null_value", lambda p: _update_attr_in_project(p, "attr-r2-desc", None, ticket=31)),
                ("missing_value_key", lambda p: _update_attr_in_project(p, "attr-r2-desc", None, ticket=31, remove_value_key=True)),
                ("whitespace_value", lambda p: _update_attr_in_project(p, "attr-r2-desc", "   ", ticket=31)),
            ):
                with self.subTest(direct_exec=label):
                    copy_proj = _create_project(tmp_dir / f"copy-{label}", r2_desc_value="")
                    mutator(copy_proj)
                    with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write:
                        with self.assertRaises(BoardGuardError) as ctx:
                            execute_whitelisted_edit(
                                str(sentinel),
                                copy_proj,
                                plan["operation"],
                                plan["target"],
                                tmp_dir / f"ev-{label}",
                            )
                    self.assertEqual(ctx.exception.code, "PLAN_TARGET_MISMATCH")
                    mock_write.assert_not_called()

        # 13. 确认后目标属性被删除或替换为新属性 ID
        with TemporaryDirectory(prefix="BoardGuard-neg-postconfirm-attr-") as tmp:
            tmp_dir = Path(tmp)
            project, task_dir, sentinel, flag, _, _, plan, _ = _prepare_confirmed_empty_task(tmp_dir)
            _delete_attr_in_project(project, "attr-r2-desc", ticket=30)
            with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write:
                with self.assertRaises(BoardGuardError) as ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(ctx.exception.code, "BASELINE_CHANGED")
            self.assertFalse(flag.exists())
            mock_write.assert_not_called()

            # 直接调用 execute_whitelisted_edit：副本属性被删除或被替换为不同 ID
            copy_del = _create_project(tmp_dir / "copy-del", omit_r2_desc=True)
            copy_rep = _create_project(tmp_dir / "copy-rep", r2_desc_value="", r2_desc_attr_id="attr-r2-desc-new")
            for label, target_proj in (("deleted", copy_del), ("replaced_id", copy_rep)):
                with self.subTest(direct_exec=label):
                    with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write:
                        with self.assertRaises(BoardGuardError) as ctx:
                            execute_whitelisted_edit(
                                str(sentinel),
                                target_proj,
                                plan["operation"],
                                plan["target"],
                                tmp_dir / f"ev-{label}",
                            )
                    self.assertEqual(ctx.exception.code, "PLAN_TARGET_MISMATCH")
                    mock_write.assert_not_called()

        # 14. 计划、确认记录、契约或原生空值查询证据遭到篡改
        tamper_scenarios = ("plan_new_value", "plan_source_only_resigned", "confirmation_target", "contract_before", "q2_source_only")
        for scenario in tamper_scenarios:
            with self.subTest(tamper=scenario), TemporaryDirectory(prefix=f"BoardGuard-neg-tamper-{scenario}-") as tmp:
                tmp_dir = Path(tmp)
                _, task_dir, sentinel, flag, _, _, _, _ = _prepare_confirmed_empty_task(tmp_dir)
                plan_path = task_dir / "03_plan.json"
                conf_path = task_dir / "04_confirmation.json"
                contract_path = task_dir / "04_contract.json"
                q2_path = task_dir / "02_get_attribute.json"

                if scenario == "plan_new_value":
                    p = json.loads(plan_path.read_text(encoding="utf-8"))
                    p["target"]["new_value"] = "被篡改的新值"
                    plan_path.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
                    expected_codes = ("PLAN_TAMPERED",)
                elif scenario == "plan_source_only_resigned":
                    p = json.loads(plan_path.read_text(encoding="utf-8"))
                    p["target"]["value_source"] = "schematic_source_only"
                    body = {k: p[k] for k in ("plan_version", "operation", "user_task", "project_path", "baseline_files", "target", "allowed_scope")}
                    p["plan_sha256"] = canonical_sha256(body)
                    plan_path.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
                    c = json.loads(conf_path.read_text(encoding="utf-8"))
                    c["plan_sha256"] = p["plan_sha256"]
                    c["frozen_target"] = p["target"]
                    conf_path.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
                    expected_codes = ("PLAN_TAMPERED",)
                elif scenario == "confirmation_target":
                    c = json.loads(conf_path.read_text(encoding="utf-8"))
                    c["frozen_target"]["new_value"] = "被篡改"
                    conf_path.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
                    expected_codes = ("CONFIRMATION_MISMATCH",)
                elif scenario == "contract_before":
                    ct = json.loads(contract_path.read_text(encoding="utf-8"))
                    ct["before"] = "伪造旧值"
                    contract_path.write_text(json.dumps(ct, ensure_ascii=False), encoding="utf-8")
                    expected_codes = ("CONTRACT_TAMPERED",)
                else:
                    q2_data = json.loads(q2_path.read_text(encoding="utf-8"))
                    q2_data["value_source"] = "schematic_source_only"
                    q2_path.write_text(json.dumps(q2_data, ensure_ascii=False), encoding="utf-8")
                    expected_codes = ("EMPTY_VALUE_EVIDENCE_INVALID",)

                with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as mock_write:
                    with self.assertRaises(BoardGuardError) as ctx:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertIn(ctx.exception.code, expected_codes)
                self.assertFalse(flag.exists())
                mock_write.assert_not_called()

    # ------------------------------------------------------------------
    # 负例 17~19: 独立验收器判定拒绝（目标未写、额外改其他器件、基线空值证据缺失、U4 兼容负例）
    # ------------------------------------------------------------------
    def test_negative_verifier_rejects_unwritten_extra_edit_missing_and_u4_regressions(self):
        with TemporaryDirectory(prefix="BoardGuard-neg-judge-") as tmp:
            tmp_dir = Path(tmp)
            target_text = "【BoardGuard 首次填写验收】请复核。"
            contract = {"version": 1, "designator": "R2", "field": "Description", "before": "", "after": target_text}
            baseline = _create_project(tmp_dir / "base", r2_desc_value="")

            # 17. 目标没有实际写入（候选仍为空字符串） -> FAIL, findings=["目标未达成"]
            cand_unwritten = tmp_dir / "cand-unwritten"
            shutil.copytree(baseline, cand_unwritten)
            verdict_unwritten = judge(
                baseline,
                cand_unwritten,
                (_make_probe(r2_desc=""), _make_probe(r2_desc="")),
                (compute_manifest(baseline), compute_manifest(cand_unwritten)),
                contract,
            )
            self.assertEqual(verdict_unwritten["status"], "FAIL")
            self.assertEqual(verdict_unwritten["findings"], ["目标未达成"])
            self.assertEqual(verdict_unwritten["target"]["actual"], "")
            # 桌面格式化清晰呈现空字符串，而非空白冒号
            self.assertIn('原说明为空（""）', format_standalone_review_result({
                "verdict": "FAIL",
                "exit_code": 1,
                "report": verdict_unwritten,
                "contract": contract,
                "baseline_preserved": True,
                "candidate_preserved": True,
                "baseline_file_count": 3,
                "candidate_file_count": 3,
            }))
            self.assertIn('原说明为空（""）', format_verification_result_text({
                "overall_status": "FAIL",
                "original_preserved": True,
                "candidate_matches_verified_report": True,
                "original_hashes_before": {"a": "1"},
                "verification": {**verdict_unwritten, "exit_code": 1},
            }))

            # 18. 目标已经达到，但额外修改另一个器件 R1 -> FAIL 且定位 R1
            cand_extra = tmp_dir / "cand-extra"
            shutil.copytree(baseline, cand_extra)
            _update_attr_in_project(cand_extra, "attr-r2-desc", target_text, ticket=25, z_index=29)
            _update_attr_in_project(cand_extra, "attr-r1-desc", "越权修改R1", ticket=26, z_index=12, parent_id="comp-r1")
            verdict_extra = judge(
                baseline,
                cand_extra,
                (_make_probe(r2_desc=""), _make_probe(r2_desc=target_text, r1_desc="越权修改R1")),
                (compute_manifest(baseline), compute_manifest(cand_extra)),
                contract,
            )
            self.assertEqual(verdict_extra["status"], "FAIL")
            self.assertIn("发现未授权变更", verdict_extra["findings"])
            self.assertEqual(
                verdict_extra["unapproved_native_changes"].get("fields"),
                [["R1", "Description", "已有非空说明", "越权修改R1"]],
            )

            # 基线为 None 或缺少 value 键或原生缺字段 -> judge 抛 ValueError（独立验收转为 UNKNOWN，禁止 PASS）
            for label, base_val, base_probe in (
                ("base_null", None, _make_probe(r2_desc="")),
                ("base_missing_key", _MISSING, _make_probe(r2_desc="")),
                ("base_native_missing_field", "", _make_probe(omit_r2_desc=True)),
            ):
                with self.subTest(case=label):
                    b_bad = _create_project(tmp_dir / f"base-{label}", r2_desc_value=base_val)
                    c_fill = tmp_dir / f"cand-{label}"
                    shutil.copytree(b_bad, c_fill)
                    _update_attr_in_project(c_fill, "attr-r2-desc", target_text, ticket=25, z_index=29)
                    with self.assertRaises(ValueError):
                        judge(
                            b_bad,
                            c_fill,
                            (base_probe, _make_probe(r2_desc=target_text)),
                            (compute_manifest(b_bad), compute_manifest(c_fill)),
                            contract,
                        )

            # 19. 已有 U4 旧格式隐藏说明兼容在空白首填场景下仍严格守住正负边界
            legacy_orig = {
                "parentId": "comp-r2",
                "key": "Description",
                "value": "",
                "x": None,
                "y": None,
                "rotation": 0,
                "keyVisible": False,
                "valueVisible": False,
                "version": "2.0",
                "groupId": "",
                "zIndex": 372,
            }
            legacy_saved = {k: v for k, v in legacy_orig.items() if k not in {"version", "groupId"}}
            legacy_saved["value"] = target_text
            legacy_saved["zIndex"] = 36
            self.assertEqual(
                target_presentation_change(legacy_orig, legacy_saved),
                {"version": ["2.0", None], "groupId": ["", None], "zIndex": [372, 36]},
            )
            # U4 负例：非空 groupId、version!=2.0、变为可见、坐标非空均不允许
            self.assertEqual(target_presentation_change(legacy_orig | {"groupId": "g1"}, legacy_saved), {})
            self.assertEqual(target_presentation_change(legacy_orig | {"version": "3.0"}, legacy_saved), {})
            self.assertEqual(target_presentation_change(legacy_orig, legacy_saved | {"valueVisible": True}), {})
            self.assertEqual(target_presentation_change(legacy_orig, legacy_saved | {"x": 5}), {})
            self.assertEqual(target_presentation_change(legacy_orig, legacy_saved | {"groupId": None}), {})

            # 全量 judge 核验 U4 格式空白首填：合规通过、额外改动 valueVisible 拒绝
            u4_base = _create_project(
                tmp_dir / "u4-base",
                r2_desc_value="",
                r2_extra_attr_fields={"rotation": 0, "keyVisible": False, "valueVisible": False, "version": "2.0", "groupId": "", "zIndex": 372},
            )
            u4_ok = tmp_dir / "u4-ok"
            shutil.copytree(u4_base, u4_ok)
            _update_attr_in_project(
                u4_ok,
                "attr-r2-desc",
                target_text,
                ticket=25,
                z_index=36,
                extra_fields={"rotation": 0, "keyVisible": False, "valueVisible": False},
            )
            u4_pass = judge(
                u4_base,
                u4_ok,
                (_make_probe(r2_desc=""), _make_probe(r2_desc=target_text)),
                (compute_manifest(u4_base), compute_manifest(u4_ok)),
                contract,
            )
            self.assertEqual(u4_pass["status"], "PASS")
            self.assertEqual(
                u4_pass["target_save_metadata"],
                {"version": ["2.0", None], "groupId": ["", None], "zIndex": [372, 36]},
            )

            u4_bad_vis = tmp_dir / "u4-bad-vis"
            shutil.copytree(u4_base, u4_bad_vis)
            _update_attr_in_project(
                u4_bad_vis,
                "attr-r2-desc",
                target_text,
                ticket=25,
                z_index=36,
                extra_fields={"rotation": 0, "keyVisible": False, "valueVisible": True},
            )
            u4_fail = judge(
                u4_base,
                u4_bad_vis,
                (_make_probe(r2_desc=""), _make_probe(r2_desc=target_text)),
                (compute_manifest(u4_base), compute_manifest(u4_bad_vis)),
                contract,
            )
            self.assertEqual(u4_fail["status"], "FAIL")
            self.assertIn("发现未授权的工程源记录变更", u4_fail["findings"])

    # ------------------------------------------------------------------
    # F1 专项回归（7.1 & 7.4）：原生证据完整性、缓存失效重查、写入前拦截证明
    # ------------------------------------------------------------------
    def test_f1_native_probe_integrity_and_early_interception_before_write(self):
        # 1. 正常正例对照：证实测试替身与写入器计数器确实会触发（writer_calls == 1）
        with TemporaryDirectory(prefix="BoardGuard-f1-control-") as tmp:
            tmp_dir = Path(tmp)
            project, task_dir, sentinel, _, _, _, _, _ = _prepare_confirmed_empty_task(tmp_dir)
            orig_hashes = compute_manifest(project)
            with (
                mock.patch("boardguard.workflow.session.query_doctor", return_value={"connected": True}),
                mock.patch(
                    "boardguard.workflow.session.execute_whitelisted_edit",
                    side_effect=RuntimeError("control_writer_reached"),
                ) as writer_mock,
            ):
                with self.assertRaisesRegex(RuntimeError, "control_writer_reached"):
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(writer_mock.call_count, 1)
            self.assertTrue((task_dir / "05_baseline_snapshot").is_dir())
            self.assertTrue((task_dir / "05_candidate_copy").is_dir())
            self.assertEqual(compute_manifest(project), orig_hashes)

        # 2~15. 全部异常原生证据与属性查询冲突：必须在复制副本和调用写入器前拦截且记入 tool_calls.json
        def _mutate_probe(td: Path, mutator):
            probe_path = td / "evidence" / "baseline-probe" / "baseline-schematic.json"
            data = json.loads(probe_path.read_text(encoding="utf-8"))
            mutator(data, probe_path)
            if probe_path.is_file() and isinstance(data, dict):
                probe_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def _strip_probe_sha_binding(td: Path):
            """同时验证即使移除可选指纹绑定（兼容历史计划），语义校验仍能独立拦下各类异常。"""
            for fname in ("02_get_attribute.json", "03_plan.json", "04_confirmation.json"):
                fp = td / fname
                if not fp.is_file():
                    continue
                obj = json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    continue
                if fname == "02_get_attribute.json":
                    obj.pop("native_probe_sha256", None)
                elif fname == "03_plan.json":
                    obj["target"].pop("native_probe_sha256", None)
                    body = {
                        k: obj[k]
                        for k in (
                            "plan_version",
                            "operation",
                            "user_task",
                            "project_path",
                            "baseline_files",
                            "target",
                            "allowed_scope",
                        )
                    }
                    obj["plan_sha256"] = canonical_sha256(body)
                elif fname == "04_confirmation.json":
                    plan_obj = json.loads((td / "03_plan.json").read_text(encoding="utf-8"))
                    obj["frozen_target"].pop("native_probe_sha256", None)
                    obj["plan_sha256"] = plan_obj["plan_sha256"]
                fp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

        def _mutate_q2(td: Path, fn):
            q2_path = td / "02_get_attribute.json"
            obj = json.loads(q2_path.read_text(encoding="utf-8"))
            res = fn(obj)
            if isinstance(res, str):
                q2_path.write_text(res, encoding="utf-8")
            else:
                q2_path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

        abnormal_cases = [
            (
                "missing_probe_file",
                lambda td: (td / "evidence" / "baseline-probe" / "baseline-schematic.json").unlink(),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "probe_ok_false_with_value",
                lambda td: _mutate_probe(td, lambda d, _: d.__setitem__("ok", False)),
                ("NATIVE_PROBE_FAILED",),
                True,
            ),
            (
                "probe_missing_ok_key",
                lambda td: _mutate_probe(td, lambda d, _: d.pop("ok", None)),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_wrong_document_uuid",
                lambda td: _mutate_probe(td, lambda d, _: d["value"]["document"].__setitem__("uuid", "other-sheet-uuid")),
                ("NATIVE_PROBE_SHEET_MISMATCH",),
                True,
            ),
            (
                "probe_missing_document",
                lambda td: _mutate_probe(td, lambda d, _: d["value"].pop("document", None)),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_wrong_document_type_pcb",
                lambda td: _mutate_probe(td, lambda d, _: d["value"]["document"].__setitem__("documentType", 3)),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_wrong_document_type_bool",
                lambda td: _mutate_probe(td, lambda d, _: d["value"]["document"].__setitem__("documentType", True)),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_null_netlist",
                lambda td: _mutate_probe(td, lambda d, _: d["value"].__setitem__("netlist", None)),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_invalid_components_list",
                lambda td: _mutate_probe(td, lambda d, _: d["value"]["netlist"].__setitem__("components", [])),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_component_missing_props",
                lambda td: _mutate_probe(
                    td, lambda d, _: d["value"]["netlist"]["components"]["uid-r2"].__setitem__("props", None)
                ),
                ("NATIVE_PROBE_INVALID",),
                True,
            ),
            (
                "probe_missing_target_component",
                lambda td: _mutate_probe(td, lambda d, _: d["value"]["netlist"]["components"].pop("uid-r2", None)),
                ("NATIVE_COMPONENT_MISSING",),
                True,
            ),
            (
                "probe_missing_target_field",
                lambda td: _mutate_probe(
                    td, lambda d, _: d["value"]["netlist"]["components"]["uid-r2"]["props"].pop("Description", None)
                ),
                ("NATIVE_FIELD_MISSING",),
                True,
            ),
            (
                "probe_nonzero_exit_file",
                lambda td: (td / "evidence" / "baseline-probe" / "baseline-schematic.exit.txt").write_text("1\nerr\n", encoding="utf-8"),
                ("NATIVE_PROBE_FAILED",),
                True,
            ),
            (
                "probe_sha256_tampered_with_binding_active",
                lambda td: _mutate_probe(td, lambda d, _: d.__setitem__("extra_tamper", 1)),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_current_value_conflicts_with_dual_empty",
                lambda td: _mutate_q2(td, lambda o: o.__setitem__("current_value", "非空冲突值")),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_replaced_with_other_target",
                lambda td: _mutate_q2(td, lambda o: o.update({"designator": "R1", "component_id": "comp-r1"})),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_replaced_with_other_sheet",
                lambda td: _mutate_q2(td, lambda o: o.__setitem__("sheet_uuid", "other-sheet-9999")),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_is_json_array",
                lambda td: (td / "02_get_attribute.json").write_text("[]", encoding="utf-8"),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_is_empty_file",
                lambda td: (td / "02_get_attribute.json").write_text("   ", encoding="utf-8"),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
            (
                "q2_is_broken_json",
                lambda td: (td / "02_get_attribute.json").write_text("{broken json", encoding="utf-8"),
                ("EMPTY_VALUE_EVIDENCE_INVALID",),
                False,
            ),
        ]

        for label, mutate_fn, expected_codes, strip_sha in abnormal_cases:
            with self.subTest(case=label), TemporaryDirectory(prefix=f"BoardGuard-f1-{label}-") as tmp:
                tmp_dir = Path(tmp)
                project, task_dir, sentinel, flag, _, _, _, _ = _prepare_confirmed_empty_task(tmp_dir)
                orig_hashes = compute_manifest(project)
                if strip_sha:
                    _strip_probe_sha_binding(task_dir)
                mutate_fn(task_dir)
                with (
                    mock.patch("boardguard.workflow.session.query_doctor", return_value={}),
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_mock,
                    mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_mock,
                ):
                    with self.assertRaises(BoardGuardError) as ctx:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertIn(ctx.exception.code, expected_codes)
                self.assertEqual(writer_mock.call_count, 0)
                self.assertEqual(native_mock.call_count, 0)
                self.assertFalse(flag.exists())
                self.assertFalse((task_dir / "05_baseline_snapshot").exists())
                self.assertFalse((task_dir / "05_candidate_copy").exists())
                self.assertFalse((task_dir / "05_execution.json").exists())
                self.assertEqual(compute_manifest(project), orig_hashes)
                log_entries = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
                self.assertFalse(log_entries[-1]["ok"])
                self.assertEqual(log_entries[-1]["step"], "execute-and-verify")
                self.assertEqual(log_entries[-1]["error"]["error_code"], ctx.exception.code)
                self.assertTrue(log_entries[-1]["error"]["error"].strip())

        # 16. 原生缓存损坏/失败/错页时再次查询：必须放弃失效缓存并重新调用 read_schematic_probe
        cache_corruptions = [
            ("cache_ok_false", lambda p: p.write_text(json.dumps({"ok": False, "value": _make_probe(r2_desc="")}), encoding="utf-8")),
            (
                "cache_wrong_sheet",
                lambda p: p.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "value": {
                                **_make_probe(r2_desc=""),
                                "document": {"uuid": "other-sheet", "documentType": 1},
                            },
                        }
                    ),
                    encoding="utf-8",
                ),
            ),
            ("cache_broken_json", lambda p: p.write_text("{corrupt", encoding="utf-8")),
            (
                "cache_null_netlist",
                lambda p: p.write_text(
                    json.dumps({"ok": True, "value": {**_make_probe(r2_desc=""), "netlist": None}}),
                    encoding="utf-8",
                ),
            ),
        ]
        for label, corrupt_fn in cache_corruptions:
            # 16a: 重查失败 -> 不沿用坏缓存，不生成 02_get_attribute.json，无法生成计划，且失败写入 tool_calls.json
            with self.subTest(case=f"{label}_reprobe_fail"), TemporaryDirectory(prefix=f"BoardGuard-cache-fail-") as tmp:
                tmp_dir = Path(tmp)
                project = _create_project(tmp_dir / "proj", r2_desc_value="")
                task_dir = tmp_dir / "task"
                init_task(project, "首次填写 R2", task_dir=task_dir, cli=sys.executable)
                q1 = find_component_step(task_dir, "R2")["result"]
                probe_file = task_dir / "evidence" / "baseline-probe" / "baseline-schematic.json"
                probe_file.parent.mkdir(parents=True, exist_ok=True)
                corrupt_fn(probe_file)
                with mock.patch(
                    "boardguard.workflow.session.read_schematic_probe",
                    side_effect=RuntimeError("simulated_reprobe_failure"),
                ) as reprobe_mock:
                    with self.assertRaises(BoardGuardError) as ctx:
                        get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)
                self.assertEqual(reprobe_mock.call_count, 1)
                self.assertEqual(ctx.exception.code, "EDA_READ_FAILED")
                self.assertFalse((task_dir / "02_get_attribute.json").exists())
                self.assertFalse(probe_file.exists())
                with self.assertRaises(BoardGuardError) as plan_ctx:
                    create_plan_step(task_dir, append_text="合法首填")
                self.assertEqual(plan_ctx.exception.code, "MISSING_PREREQUISITE")
                self.assertFalse((task_dir / "03_plan.json").exists())

            # 16b: 重查返回有效新数据 -> 刷新缓存并正常生成计划
            with self.subTest(case=f"{label}_reprobe_ok"), TemporaryDirectory(prefix=f"BoardGuard-cache-ok-") as tmp:
                tmp_dir = Path(tmp)
                project = _create_project(tmp_dir / "proj", r2_desc_value="")
                task_dir = tmp_dir / "task"
                init_task(project, "首次填写 R2", task_dir=task_dir, cli=sys.executable)
                q1 = find_component_step(task_dir, "R2")["result"]
                probe_file = task_dir / "evidence" / "baseline-probe" / "baseline-schematic.json"
                probe_file.parent.mkdir(parents=True, exist_ok=True)
                corrupt_fn(probe_file)
                with mock.patch(
                    "boardguard.workflow.session.read_schematic_probe",
                    return_value=_make_probe(r2_desc=""),
                ) as reprobe_mock:
                    q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)["result"]
                self.assertEqual(reprobe_mock.call_count, 1)
                self.assertEqual(q2["current_value"], "")
                self.assertTrue(q2.get("native_probe_sha256"))
                plan = create_plan_step(task_dir, append_text="重查后合法首填")["plan"]
                self.assertEqual(plan["status"], "PENDING_CONFIRMATION")
                self.assertEqual(plan["target"]["native_probe_sha256"], q2["native_probe_sha256"])

    # ------------------------------------------------------------------
    # F2 专项回归（7.2）：缺 value 键与合法继承值在查询、规划、直接执行器与独立验收器全链路一致
    # ------------------------------------------------------------------
    def test_f2_missing_value_key_vs_inherited_value_consistency_across_all_layers(self):
        # 1. 源记录完全缺少 value 键 + 原生返回非空继承值 / "" / None -> 全链路统一拒绝进入可执行计划与写入
        for native_label, native_val in (("inherited", "库继承说明"), ("empty", ""), ("null", None)):
            with self.subTest(missing_key_native=native_label), TemporaryDirectory(prefix="BoardGuard-f2-nokey-") as tmp:
                tmp_dir = Path(tmp)
                project = _create_project(tmp_dir / "proj", r2_desc_value=_MISSING)
                task_dir = tmp_dir / "task"
                init_task(project, "追加说明", task_dir=task_dir, cli=sys.executable)
                q1 = find_component_step(task_dir, "R2")["result"]
                with mock.patch(
                    "boardguard.workflow.session.read_schematic_probe",
                    return_value=_make_probe(r2_desc=native_val),
                ):
                    q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)["result"]
                self.assertFalse(q2["source_has_value_key"])
                self.assertIsNone(q2["current_value"])
                self.assertEqual(q2["native_value"], native_val)
                with self.assertRaises(BoardGuardError) as ctx:
                    create_plan_step(task_dir, append_text=" [备注]")
                self.assertEqual(ctx.exception.code, "MISSING_ATTRIBUTE_VALUE_KEY")
                self.assertFalse((task_dir / "03_plan.json").exists())

                # 即使手动把 current_value 伪造成非空值传入 build_plan，只要 source_has_value_key=False 仍拦截
                with self.assertRaises(BoardGuardError) as plan_ctx:
                    build_plan(
                        user_task="追加说明",
                        baseline_manifest=compute_manifest(project),
                        query1_result=q1,
                        query2_result={**q2, "current_value": "伪造继承值"},
                        append_text=" [备注]",
                    )
                self.assertEqual(plan_ctx.exception.code, "MISSING_ATTRIBUTE_VALUE_KEY")

                # 绕过规划器直接调用受限执行器 execute_whitelisted_edit -> 同样在写入前拒绝，native_modify_attribute=0
                for target_current in ("", "库继承说明"):
                    direct_target = {
                        "designator": "R2",
                        "component_id": "comp-r2",
                        "sheet_uuid": "sheet-uuid-0001",
                        "schematic_path": "sch/Schematic1/P1.esch2",
                        "field": "Description",
                        "attribute_key": ["ATTR", "attr-r2-desc"],
                        "attribute_id": "attr-r2-desc",
                        "current_value": target_current,
                        "new_value": (target_current + " [备注]").strip(),
                        "value_source": "easyeda_native_and_source",
                    }
                    with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_mock:
                        with self.assertRaises(BoardGuardError) as exec_ctx:
                            execute_whitelisted_edit(
                                sys.executable,
                                project,
                                "update_schematic_description",
                                direct_target,
                                tmp_dir / f"ev-{target_current or 'empty'}",
                            )
                    self.assertEqual(exec_ctx.exception.code, "PLAN_TARGET_MISMATCH")
                    self.assertIn("缺少 value 键", exec_ctx.exception.message)
                    self.assertEqual(native_mock.call_count, 0)

                # 独立验收器对缺少 value 键的基线同样明确拒绝
                cand = tmp_dir / "cand"
                shutil.copytree(project, cand)
                _update_attr_in_project(cand, "attr-r2-desc", "库继承说明 [备注]", ticket=25, z_index=29)
                with self.assertRaises(ValueError) as judge_ctx:
                    judge(
                        project,
                        cand,
                        (_make_probe(r2_desc="库继承说明"), _make_probe(r2_desc="库继承说明 [备注]")),
                        (compute_manifest(project), compute_manifest(cand)),
                        {"version": 1, "designator": "R2", "field": "Description", "before": "库继承说明", "after": "库继承说明 [备注]"},
                    )
                self.assertIn("缺少 value 键", str(judge_ctx.exception))

        # 2. 明确 value:null 与明确 value:"" 搭配非空继承值，以及正常非空追加/替换 -> 均保持原有已验证能力
        for label, src_val, nat_val, mode, text in (
            ("explicit_null_inherited", None, "库继承说明", EDIT_MODE_APPEND, " [续写]"),
            ("explicit_empty_inherited", "", "库继承说明", EDIT_MODE_APPEND, " [续写]"),
            ("normal_nonempty_append", "原始说明", "原始说明", EDIT_MODE_APPEND, " [追加]"),
            ("normal_nonempty_replace", "原始说明", "原始说明", EDIT_MODE_REPLACE, "整段替换新说明"),
        ):
            with self.subTest(consistent_case=label), TemporaryDirectory(prefix=f"BoardGuard-f2-{label}-") as tmp:
                tmp_dir = Path(tmp)
                project = _create_project(tmp_dir / "proj", r2_desc_value=src_val)
                task_dir = tmp_dir / "task"
                init_task(project, "修改说明", task_dir=task_dir, cli=sys.executable)
                q1 = find_component_step(task_dir, "R2")["result"]
                with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc=nat_val)):
                    q2 = get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)["result"]
                self.assertTrue(q2["source_has_value_key"])
                self.assertEqual(q2["current_value"], nat_val)
                if mode == EDIT_MODE_APPEND:
                    plan = create_plan_step(task_dir, append_text=text)["plan"]
                    expected_after = nat_val + text
                else:
                    plan = create_plan_step(task_dir, new_value=text)["plan"]
                    expected_after = text
                self.assertEqual(plan["target"]["new_value"], expected_after)
                with mock.patch("boardguard.adapters.easyeda.native_modify_attribute", return_value={"ok": True}) as native_mock:
                    execute_whitelisted_edit(
                        sys.executable,
                        project,
                        plan["operation"],
                        plan["target"],
                        tmp_dir / "ev",
                    )
                self.assertEqual(native_mock.call_count, 1)

    # ------------------------------------------------------------------
    # F3 专项回归（7.3）：非法验收规则 field 类型、损坏原生网表与缺失属性的可读中文报错
    # ------------------------------------------------------------------
    def test_f3_malformed_rules_null_netlist_and_readable_missing_attribute_errors(self):
        with TemporaryDirectory(prefix="BoardGuard-f3-") as tmp:
            tmp_dir = Path(tmp)
            # 1. 合法 Description 与 Value 规则继续通过
            for idx, valid_rule in enumerate(
                (
                    {"version": 1, "designator": "R2", "field": "Description", "before": "", "after": "首填说明"},
                    {"version": 1, "designator": "R2", "field": "Value", "before": "4.7kΩ", "after": "10kΩ"},
                )
            ):
                p = tmp_dir / f"valid-{idx}.json"
                p.write_text(json.dumps(valid_rule, ensure_ascii=False), encoding="utf-8")
                _, _, parsed, _ = _validate_rule_file(p)
                self.assertEqual(parsed, valid_rule)

            # 2. 非法 field 输入（空串、null、数组、对象、数字、布尔值、未授权字段）均产生结构化中文错误，不暴露 TypeError
            bad_fields = [
                ("empty_str", ""),
                ("none", None),
                ("list", []),
                ("dict", {}),
                ("number", 123),
                ("bool_true", True),
                ("bool_false", False),
                ("unauthorized", "Footprint"),
            ]
            for label, bad_field in bad_fields:
                with self.subTest(bad_field=label):
                    raw = json.dumps(
                        {"version": 1, "designator": "C2", "field": bad_field, "before": "旧值", "after": "新值"},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    with self.assertRaises(ValueError) as v_ctx:
                        read_contract(raw)
                    self.assertNotIn("unhashable", str(v_ctx.exception))

                    rule_path = tmp_dir / f"bad-{label}.json"
                    rule_path.write_bytes(raw)
                    with self.assertRaises(BoardGuardError) as b_ctx:
                        _validate_rule_file(rule_path)
                    self.assertEqual(b_ctx.exception.code, "INVALID_RULE_FILE")
                    self.assertNotIn("unhashable", b_ctx.exception.message)

            # 3. 规则文件非 JSON 对象 / 损坏 JSON / 空文件
            for label, content in (("array", "[]"), ("broken", "{bad"), ("empty", "")):
                with self.subTest(bad_rule_file=label):
                    rp = tmp_dir / f"bad-file-{label}.json"
                    rp.write_text(content, encoding="utf-8")
                    with self.assertRaises(BoardGuardError) as b_ctx:
                        _validate_rule_file(rp)
                    self.assertEqual(b_ctx.exception.code, "INVALID_RULE_FILE")

            # 4. 独立验收器 judge：缺失目标属性（基线 / 候选）与 netlist=None 均输出可读中文原因（无 unpack / subscriptable）
            base_ok = _create_project(tmp_dir / "base-ok", r2_desc_value="")
            cand_missing = _create_project(tmp_dir / "cand-missing", omit_r2_desc=True)
            contract = {"version": 1, "designator": "R2", "field": "Description", "before": "", "after": "新说明"}

            with self.assertRaises(ValueError) as cand_ctx:
                judge(
                    base_ok,
                    cand_missing,
                    (_make_probe(r2_desc=""), _make_probe(r2_desc="")),
                    (compute_manifest(base_ok), compute_manifest(cand_missing)),
                    contract,
                )
            self.assertIn("候选工程", str(cand_ctx.exception))
            self.assertIn("R2", str(cand_ctx.exception))
            self.assertIn("Description", str(cand_ctx.exception))
            self.assertNotIn("not enough values to unpack", str(cand_ctx.exception))

            with self.assertRaises(ValueError) as base_ctx:
                judge(
                    cand_missing,
                    base_ok,
                    (_make_probe(r2_desc=""), _make_probe(r2_desc="新说明")),
                    (compute_manifest(cand_missing), compute_manifest(base_ok)),
                    contract,
                )
            self.assertIn("基线工程", str(base_ctx.exception))
            self.assertIn("R2", str(base_ctx.exception))
            self.assertIn("Description", str(base_ctx.exception))
            self.assertNotIn("not enough values to unpack", str(base_ctx.exception))

            with self.assertRaises(ValueError) as nl_ctx:
                judge(
                    base_ok,
                    base_ok,
                    ({**_make_probe(r2_desc=""), "netlist": None}, _make_probe(r2_desc="")),
                    (compute_manifest(base_ok), compute_manifest(base_ok)),
                    contract,
                )
            self.assertIn("netlist", str(nl_ctx.exception))
            self.assertNotIn("not subscriptable", str(nl_ctx.exception))

    # ------------------------------------------------------------------
    # P1/P2/P3 专项回归（8.1）：同一异常在生成计划前、确认前、执行前三个阶段逐项拦截
    # ------------------------------------------------------------------
    def test_p1_p2_p3_staged_conflicts_blocked_at_plan_confirm_and_execute(self):
        def _build_task_up_to_stage(tmp_dir: Path, stage: str, *, r2_source_val="", r2_native_val=""):
            project = _create_project(tmp_dir / "proj", r2_desc_value=r2_source_val)
            task_dir = tmp_dir / "task"
            sentinel, _ = _make_verified_cli_sentinel(tmp_dir)
            init_task(project, "修改 R2 说明", model_id="staged-test", task_dir=task_dir, cli=str(sentinel))
            q1 = find_component_step(task_dir, "R2")["result"]
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc=r2_native_val)):
                get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)
            if stage in ("confirm", "execute"):
                plan = create_plan_step(task_dir, append_text=" [备注]")["plan"]
            if stage == "execute":
                confirm_plan_step(task_dir, confirmed_by="staged_unit_test", expected_plan_sha256=plan["plan_sha256"])
            return project, task_dir, sentinel

        def _mut_q2(td: Path, fn):
            q2_path = td / "02_get_attribute.json"
            data = json.loads(q2_path.read_text(encoding="utf-8"))
            fn(data)
            q2_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def _mut_probe(td: Path, fn):
            probe_path = td / "evidence" / "baseline-probe" / "baseline-schematic.json"
            data = json.loads(probe_path.read_text(encoding="utf-8"))
            fn(data)
            probe_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        staged_anomalies = [
            ("empty_current_conflict", "", "", lambda td: _mut_q2(td, lambda d: d.__setitem__("current_value", "不应出现的原文"))),
            ("nonempty_current_conflict_empty", "已有说明", "已有说明", lambda td: _mut_q2(td, lambda d: d.__setitem__("current_value", ""))),
            ("nonempty_current_conflict_other", "已有说明", "已有说明", lambda td: _mut_q2(td, lambda d: d.__setitem__("current_value", "伪造原文"))),
            ("missing_q2", "", "", lambda td: (td / "02_get_attribute.json").unlink()),
            ("missing_probe", "", "", lambda td: (td / "evidence" / "baseline-probe" / "baseline-schematic.json").unlink()),
            ("probe_ok_false", "", "", lambda td: _mut_probe(td, lambda d: d.__setitem__("ok", False))),
            (
                "failed_exit",
                "",
                "",
                lambda td: (td / "evidence" / "baseline-probe" / "baseline-schematic.exit.txt").write_text("1\n", encoding="utf-8"),
            ),
            ("wrong_sheet", "", "", lambda td: _mut_probe(td, lambda d: d["value"]["document"].__setitem__("uuid", "other-sheet"))),
            ("null_netlist", "", "", lambda td: _mut_probe(td, lambda d: d["value"].__setitem__("netlist", None))),
            ("attribute_id_conflict", "", "", lambda td: _mut_q2(td, lambda d: d.__setitem__("attribute_id", "wrong-attr-id"))),
            ("attribute_key_conflict", "", "", lambda td: _mut_q2(td, lambda d: d.__setitem__("attribute_key", ["ATTR", "wrong-attr-id"]))),
            ("changed_probe_fingerprint", "", "", lambda td: _mut_probe(td, lambda d: d.__setitem__("durationMs", 99999))),
            ("deleted_probe_sha_in_q2", "", "", lambda td: _mut_q2(td, lambda d: d.pop("native_probe_sha256", None))),
        ]

        expected_log_step = {"plan": "create-plan", "confirm": "confirm-plan", "execute": "execute-and-verify"}

        # 正例对照：三个阶段在无异常时均可正常通过并抵达写入器与原生修改替身
        for stage in ("plan", "confirm", "execute"):
            with self.subTest(control_stage=stage), TemporaryDirectory(prefix=f"BoardGuard-ctrl-{stage}-") as tmp:
                tmp_dir = Path(tmp)
                project, task_dir, sentinel = _build_task_up_to_stage(tmp_dir, stage)
                orig_hashes = compute_manifest(project)
                with (
                    mock.patch("boardguard.workflow.session.query_doctor", return_value={}),
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit", wraps=execute_whitelisted_edit) as writer_spy,
                    mock.patch(
                        "boardguard.adapters.easyeda.native_modify_attribute",
                        side_effect=RuntimeError("control_native_reached"),
                    ) as native_spy,
                ):
                    if stage == "plan":
                        plan = create_plan_step(task_dir, append_text=" [备注]")["plan"]
                        self.assertEqual(plan["target"]["current_value"], "")
                        self.assertEqual(plan["target"]["new_value"], " [备注]")
                    if stage != "execute":
                        confirm_plan_step(task_dir, confirmed_by="staged_unit_test")
                    with self.assertRaises(BoardGuardError) as ctx:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(ctx.exception.code, "EDA_WRITE_FAILED")
                self.assertEqual(writer_spy.call_count, 1)
                self.assertEqual(native_spy.call_count, 1)
                self.assertEqual(compute_manifest(project), orig_hashes)

        # 异常案例 × 三阶段：必须在各自注入阶段提前拦截，writer=0, native=0，且写入审计日志
        for stage in ("plan", "confirm", "execute"):
            for label, src_v, nat_v, mutate_fn in staged_anomalies:
                with self.subTest(stage=stage, case=label), TemporaryDirectory(prefix=f"BoardGuard-{stage}-{label}-") as tmp:
                    tmp_dir = Path(tmp)
                    project, task_dir, sentinel = _build_task_up_to_stage(
                        tmp_dir, stage, r2_source_val=src_v, r2_native_val=nat_v
                    )
                    orig_hashes = compute_manifest(project)
                    mutate_fn(task_dir)
                    with (
                        mock.patch("boardguard.workflow.session.query_doctor", return_value={}),
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit", wraps=execute_whitelisted_edit) as writer_spy,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            if stage == "plan":
                                create_plan_step(task_dir, append_text=" [备注]")
                            elif stage == "confirm":
                                confirm_plan_step(task_dir, confirmed_by="staged_unit_test")
                            else:
                                execute_and_verify_step(task_dir, cli=str(sentinel))
                    self.assertTrue(ctx.exception.message.strip())
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertEqual(native_spy.call_count, 0)
                    if stage == "plan":
                        self.assertFalse((task_dir / "03_plan.json").exists())
                    if stage in ("plan", "confirm"):
                        self.assertFalse((task_dir / "04_confirmation.json").exists())
                        self.assertFalse((task_dir / "04_contract.json").exists())
                    self.assertFalse((task_dir / "05_baseline_snapshot").exists())
                    self.assertFalse((task_dir / "05_candidate_copy").exists())
                    self.assertFalse((task_dir / "05_execution.json").exists())
                    self.assertEqual(compute_manifest(project), orig_hashes)
                    logs = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
                    self.assertFalse(logs[-1]["ok"])
                    self.assertEqual(logs[-1]["step"], expected_log_step[stage])
                    self.assertEqual(logs[-1]["error"]["error_code"], ctx.exception.code)

    # ------------------------------------------------------------------
    # P2/P3 专项回归（8.2 & 6.3）：追加与替换双模式下的缺失字段、对象身份冲突与直接执行器防护
    # ------------------------------------------------------------------
    def test_p2_p3_append_and_replace_identity_missing_fields_and_direct_executor(self):
        def _prepare_pre_plan(tmp_dir: Path, *, r2_src="", r2_nat=""):
            project = _create_project(tmp_dir / "proj", r2_desc_value=r2_src)
            task_dir = tmp_dir / "task"
            init_task(project, "修改 R2 说明", model_id="mode-test", task_dir=task_dir, cli=sys.executable)
            q1 = find_component_step(task_dir, "R2")["result"]
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=_make_probe(r2_desc=r2_nat)):
                get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)
            return project, task_dir

        def _edit_q2(td: Path, fn):
            p = td / "02_get_attribute.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            fn(d)
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

        def _edit_q1(td: Path, fn):
            p = td / "01_find_component.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            fn(d)
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

        identity_and_missing_cases = [
            ("current_conflict_nonempty", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("current_value", "错误旧说明"))),
            ("current_conflict_null", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("current_value", None))),
            ("missing_current_value", lambda td, _: _edit_q2(td, lambda d: d.pop("current_value", None))),
            ("attribute_id_conflict", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("attribute_id", "other-attr"))),
            ("attribute_key_id_conflict", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("attribute_key", ["ATTR", "other-attr"]))),
            ("attribute_key_bad_type", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("attribute_key", ["COMPONENT", "attr-r2-desc"]))),
            ("attribute_key_bad_len", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("attribute_key", ["ATTR"]))),
            (
                "both_attr_id_and_key_fake",
                lambda td, _: _edit_q2(td, lambda d: d.update({"attribute_id": "fake-attr", "attribute_key": ["ATTR", "fake-attr"]})),
            ),
            (
                "both_attr_id_and_key_from_r1",
                lambda td, _: _edit_q2(td, lambda d: d.update({"attribute_id": "attr-r1-desc", "attribute_key": ["ATTR", "attr-r1-desc"]})),
            ),
            ("q1_r2_but_q2_r1_designator", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("designator", "R1"))),
            ("same_ref_wrong_comp_id", lambda td, _: (_edit_q1(td, lambda d: d.__setitem__("component_id", "comp-r1")), _edit_q2(td, lambda d: d.__setitem__("component_id", "comp-r1")))),
            ("q2_other_project_path", lambda td, tmp: _edit_q2(td, lambda d: d.__setitem__("project_path", str(tmp / "other-proj")))),
            ("missing_designator", lambda td, _: _edit_q2(td, lambda d: d.pop("designator", None))),
            ("missing_sheet_uuid", lambda td, _: _edit_q2(td, lambda d: d.pop("sheet_uuid", None))),
            ("missing_schematic_path", lambda td, _: _edit_q2(td, lambda d: d.pop("schematic_path", None))),
            ("missing_index_path", lambda td, _: _edit_q2(td, lambda d: d.pop("index_path", None))),
            ("missing_attribute_key", lambda td, _: _edit_q2(td, lambda d: d.pop("attribute_key", None))),
            ("missing_attribute_id", lambda td, _: _edit_q2(td, lambda d: d.pop("attribute_id", None))),
            ("missing_project_path", lambda td, _: _edit_q2(td, lambda d: d.pop("project_path", None))),
            ("null_designator", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("designator", None))),
            ("blank_sheet_uuid", lambda td, _: _edit_q2(td, lambda d: d.__setitem__("sheet_uuid", "   "))),
        ]

        for mode in (EDIT_MODE_APPEND, EDIT_MODE_REPLACE):
            plan_kwargs = {"append_text": "新备注"} if mode == EDIT_MODE_APPEND else {"new_value": "新替换说明"}
            for label, mutator in identity_and_missing_cases:
                with self.subTest(mode=mode, case=label), TemporaryDirectory(prefix=f"BoardGuard-p23-{mode}-{label}-") as tmp:
                    tmp_dir = Path(tmp)
                    project, task_dir = _prepare_pre_plan(tmp_dir)
                    orig_hashes = compute_manifest(project)
                    mutator(task_dir, tmp_dir)
                    with (
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_mock,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_mock,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            create_plan_step(task_dir, **plan_kwargs)
                    self.assertNotIn("KeyError", ctx.exception.message)
                    self.assertEqual(writer_mock.call_count, 0)
                    self.assertEqual(native_mock.call_count, 0)
                    self.assertFalse((task_dir / "03_plan.json").exists())
                    self.assertFalse((task_dir / "04_confirmation.json").exists())
                    self.assertFalse((task_dir / "04_contract.json").exists())
                    self.assertFalse((task_dir / "05_candidate_copy").exists())
                    self.assertEqual(compute_manifest(project), orig_hashes)
                    logs = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
                    self.assertFalse(logs[-1]["ok"])
                    self.assertEqual(logs[-1]["step"], "create-plan")
                    self.assertEqual(logs[-1]["error"]["error_code"], ctx.exception.code)

            # 合法库继承值在追加和替换模式均正常，且继承值冲突被拦截；Windows 反斜杠相对路径规范化不误报
            for src_val in ("", None):
                with self.subTest(mode=mode, inherited_src=src_val), TemporaryDirectory(prefix="BoardGuard-inh-mode-") as tmp:
                    tmp_dir = Path(tmp)
                    project, task_dir = _prepare_pre_plan(tmp_dir, r2_src=src_val, r2_nat="库继承说明")
                    # 模拟 Windows 反斜杠相对路径差异应合法规范化通过
                    _edit_q2(task_dir, lambda d: d.__setitem__("schematic_path", d["schematic_path"].replace("/", "\\")))
                    plan = create_plan_step(task_dir, **plan_kwargs)["plan"]
                    self.assertEqual(plan["target"]["current_value"], "库继承说明")
                    # 改为冲突原值则必须拒绝，并清理旧可执行计划
                    _edit_q2(task_dir, lambda d: d.__setitem__("current_value", "冲突非空值"))
                    with self.assertRaises(BoardGuardError) as ctx:
                        create_plan_step(task_dir, **plan_kwargs)
                    self.assertEqual(ctx.exception.code, "QUERY_VALUE_CONFLICT")
                    self.assertFalse((task_dir / "03_plan.json").exists())

        # 直接调用受限执行器：attribute_id 与 attribute_key 冲突 / 缺字段必须拒绝且 native=0
        with TemporaryDirectory(prefix="BoardGuard-direct-p2-") as tmp:
            tmp_dir = Path(tmp)
            project = _create_project(tmp_dir / "proj", r2_desc_value="")
            base_target = {
                "designator": "R2",
                "component_id": "comp-r2",
                "sheet_uuid": "sheet-uuid-0001",
                "schematic_path": "sch/Schematic1/P1.esch2",
                "field": "Description",
                "attribute_key": ["ATTR", "attr-r2-desc"],
                "attribute_id": "attr-r2-desc",
                "current_value": "",
                "new_value": "首填说明",
                "value_source": "easyeda_native_and_source",
            }
            for label, bad_target in (
                ("attr_id_conflict", {**base_target, "attribute_id": "anotherAttribute"}),
                ("missing_attr_id", {k: v for k, v in base_target.items() if k != "attribute_id"}),
                ("missing_attr_key", {k: v for k, v in base_target.items() if k != "attribute_key"}),
                ("wrong_sch_path", {**base_target, "schematic_path": "sch/Schematic1/Other.esch2"}),
            ):
                with self.subTest(direct_case=label):
                    with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_mock:
                        with self.assertRaises(BoardGuardError) as ctx:
                            execute_whitelisted_edit(
                                sys.executable,
                                project,
                                "update_schematic_description",
                                bad_target,
                                tmp_dir / f"ev-{label}",
                            )
                    self.assertEqual(ctx.exception.code, "PLAN_TARGET_MISMATCH")
                    self.assertEqual(native_mock.call_count, 0)

    # ------------------------------------------------------------------
    # 7.3 专项回归：可复用任务重新规划或重查失败后，不得沿用旧计划/旧确认/旧契约继续执行
    # ------------------------------------------------------------------
    def test_failed_replan_invalidates_stale_plan_confirmation_and_contract_preserving_history(self):
        with TemporaryDirectory(prefix="BoardGuard-stale-replan-") as tmp:
            tmp_dir = Path(tmp)
            project, task_dir, sentinel, flag, _, _, plan, _ = _prepare_confirmed_empty_task(tmp_dir)
            self.assertTrue((task_dir / "03_plan.json").is_file())
            self.assertTrue((task_dir / "04_confirmation.json").is_file())
            self.assertTrue((task_dir / "04_contract.json").is_file())

            # 篡改 02_get_attribute.json 后重新规划 -> 失败，且旧计划/确认/契约被归档并移出可执行位置
            q2_path = task_dir / "02_get_attribute.json"
            q2_data = json.loads(q2_path.read_text(encoding="utf-8"))
            q2_data["current_value"] = "冲突旧值"
            q2_path.write_text(json.dumps(q2_data, ensure_ascii=False), encoding="utf-8")

            with self.assertRaises(BoardGuardError) as ctx:
                create_plan_step(task_dir, append_text="第二次尝试")
            self.assertEqual(ctx.exception.code, "EMPTY_VALUE_EVIDENCE_INVALID")
            self.assertFalse((task_dir / "03_plan.json").exists())
            self.assertFalse((task_dir / "04_confirmation.json").exists())
            self.assertFalse((task_dir / "04_contract.json").exists())
            # 历史归档已保留旧文件供审计追溯
            archived = list((task_dir / "superseded_history").glob("*"))
            self.assertEqual(len(archived), 3)

            # 尝试继续执行旧任务 -> 必须拦截（缺少计划），不得调用写入器
            with mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_mock:
                with self.assertRaises(BoardGuardError) as exec_ctx:
                    execute_and_verify_step(task_dir, cli=str(sentinel))
            self.assertEqual(exec_ctx.exception.code, "MISSING_PLAN")
            self.assertFalse(flag.exists())
            self.assertEqual(native_mock.call_count, 0)


class LegacyNonEmptyPlanCompatibilityTests(unittest.TestCase):
    """旧版合法非空说明计划向后兼容与安全边界回归测试（不依赖本机历史归档路径、固定工程名或固定 ID）。"""

    @staticmethod
    def _create_custom_board_project(
        root: Path,
        *,
        index_name="portable-board.eprj3",
        sheet_uuid="sheet-custom-9a8b7c",
        designator="U7",
        comp_id="comp-custom-u7",
        attr_id="attr-custom-u7-desc",
        desc_value="阻容网络说明:10kΩ;精度:±1%;",
        other_designator="R9",
        other_comp_id="comp-custom-r9",
        other_attr_id="attr-custom-r9-desc",
        other_desc_value="另一器件说明",
    ):
        root.mkdir(parents=True, exist_ok=True)
        index = {
            "profile": {
                "boards": {"board-custom": {}},
                "sheets": {sheet_uuid: {"version": "1", "updateTime": 1}},
                "schematics": {"sch-custom": {"version": "1", "updateTime": 1}},
                "pcbs": {"pcb-custom": {}},
            }
        }
        (root / index_name).write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        sch_dir = root / "sch" / "MainSheet"
        sch_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": sheet_uuid, "updateTime": 1, "version": "1"}),
            _rec({"type": "COMPONENT", "ticket": 2, "id": other_comp_id}, {"x": 80, "y": 80}),
            _rec({"type": "ATTR", "ticket": 3, "id": "attr-other-ref"}, {"parentId": other_comp_id, "key": "Designator", "value": other_designator}),
            _rec(
                {"type": "ATTR", "ticket": 4, "id": other_attr_id},
                {
                    "parentId": other_comp_id,
                    "key": "Description",
                    "value": other_desc_value,
                    "x": None,
                    "y": None,
                    "rotation": None,
                    "keyVisible": None,
                    "valueVisible": None,
                    "zIndex": 11,
                },
            ),
            _rec({"type": "COMPONENT", "ticket": 5, "id": comp_id}, {"x": 260, "y": 120}),
            _rec({"type": "ATTR", "ticket": 6, "id": "attr-u7-ref"}, {"parentId": comp_id, "key": "Designator", "value": designator}),
        ]
        desc_body = {
            "parentId": comp_id,
            "key": "Description",
            "x": None,
            "y": None,
            "rotation": None,
            "keyVisible": None,
            "valueVisible": None,
            "zIndex": 31,
        }
        if desc_value is not _MISSING:
            desc_body["value"] = desc_value
        lines.append(_rec({"type": "ATTR", "ticket": 7, "id": attr_id}, desc_body))
        (sch_dir / "SheetA.esch2").write_text("".join(lines), encoding="utf-8")
        pcb_dir = root / "pcb"
        pcb_dir.mkdir(parents=True, exist_ok=True)
        (pcb_dir / "BoardA.epcb2").write_text("pcb-custom\n", encoding="utf-8")
        return {
            "root": root,
            "index_path": index_name,
            "schematic_path": "sch/MainSheet/SheetA.esch2",
            "sheet_uuid": sheet_uuid,
            "designator": designator,
            "component_id": comp_id,
            "attribute_id": attr_id,
            "other_designator": other_designator,
            "other_component_id": other_comp_id,
            "other_attribute_id": other_attr_id,
        }

    @staticmethod
    def _make_custom_probe(meta, *, desc_value="阻容网络说明:10kΩ;精度:±1%;", other_desc="另一器件说明"):
        return {
            "document": {"uuid": meta["sheet_uuid"], "documentType": 1},
            "netlist": {
                "components": {
                    "uid-other": {
                        "props": {"Designator": meta["other_designator"], "Description": other_desc},
                        "pinInfoMap": {"1": {"net": "VCC"}},
                    },
                    "uid-target": {
                        "props": {"Designator": meta["designator"], "Description": desc_value},
                        "pinInfoMap": {"1": {"net": "SIG"}, "2": {"net": "GND"}},
                    },
                }
            },
            "drc": [],
        }

    @classmethod
    def _build_legacy_task(
        cls,
        tmp_dir: Path,
        *,
        source_val="阻容网络说明:10kΩ;精度:±1%;",
        native_val="阻容网络说明:10kΩ;精度:±1%;",
        use_eda_probe=True,
        plan_style="append",
        with_plan=True,
        with_confirmation=False,
        strip_to_legacy=True,
    ):
        meta = cls._create_custom_board_project(tmp_dir / "custom-proj", desc_value=source_val)
        project = meta["root"]
        task_dir = tmp_dir / "legacy-task"
        sentinel, flag = _make_verified_cli_sentinel(tmp_dir)
        init_task(project, f"更新 {meta['designator']} 说明", model_id="legacy-compat-test", task_dir=task_dir, cli=str(sentinel))
        q1 = find_component_step(task_dir, meta["designator"])["result"]
        if use_eda_probe:
            probe = cls._make_custom_probe(meta, desc_value=native_val)
            with mock.patch("boardguard.workflow.session.read_schematic_probe", return_value=probe):
                get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=True)
        else:
            get_attribute_step(task_dir, q1["component_id"], "Description", use_eda_probe=False)

        if strip_to_legacy:
            # 还原为 bf4dfa2 之前的真实旧版 02_get_attribute.json 格式（不含 5 个后续新增字段）。
            q2_path = task_dir / "02_get_attribute.json"
            q2 = json.loads(q2_path.read_text(encoding="utf-8"))
            for modern_key in (
                "source_has_value_key",
                "native_field_present",
                "baseline_manifest_sha256",
                "native_probe_file",
                "native_probe_sha256",
            ):
                q2.pop(modern_key, None)
            q2_path.write_text(json.dumps(q2, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        plan = None
        if with_plan:
            if plan_style == "append":
                plan = create_plan_step(task_dir, append_text=" [历史兼容测试]")["plan"]
            elif plan_style == "replace":
                plan = create_plan_step(task_dir, new_value="全新替换后的器件说明")["plan"]
            elif plan_style == "legacy_replace_no_edit_mode":
                # 复现 2026-12-06 / 12-08 最早期整段替换计划（target 无 edit_mode、无 append_text、无 native_probe_sha256）。
                plan = create_plan_step(task_dir, new_value="最早期整段替换说明")["plan"]
                plan["target"].pop("edit_mode", None)
                plan["target"].pop("append_text", None)
                plan["target"].pop("native_probe_sha256", None)
                body = {
                    k: plan[k]
                    for k in ("plan_version", "operation", "user_task", "project_path", "baseline_files", "target", "allowed_scope")
                }
                plan["plan_sha256"] = canonical_sha256(body)
                (task_dir / "03_plan.json").write_text(
                    json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            else:
                raise ValueError(plan_style)

            if with_confirmation:
                confirm_plan_step(task_dir, confirmed_by="legacy_unit_test", expected_plan_sha256=plan["plan_sha256"])

        return meta, project, task_dir, sentinel, flag, plan

    # ------------------------------------------------------------------
    # 正例 8.1：旧版合法非空计划（原生追加/替换/最早期无 edit_mode/继续规划/仅源码/库继承）与新版对照
    # ------------------------------------------------------------------
    def test_legacy_nonempty_positive_plan_confirm_and_execute_without_mutating_artifacts(self):
        cases = [
            ("legacy_native_append_plan", "原有说明A", "原有说明A", True, "append", True, True),
            ("legacy_native_replace_plan", "原有说明A", "原有说明A", True, "replace", True, True),
            ("legacy_native_earliest_replace_no_edit_mode", "原有说明A", "原有说明A", True, "legacy_replace_no_edit_mode", True, True),
            ("legacy_native_continue_create_append", "原有说明A", "原有说明A", True, "append", False, True),
            ("legacy_native_continue_create_replace", "原有说明A", "原有说明A", True, "replace", False, True),
            ("legacy_source_only_nonempty", "仅源码原有说明", None, False, "append", True, True),
            ("legacy_inherited_empty_src", "", "器件库继承说明:10kΩ", True, "append", True, True),
            ("legacy_inherited_null_src", None, "器件库继承说明:10kΩ", True, "replace", True, True),
            ("modern_nonempty_control", "新版原有说明", "新版原有说明", True, "append", True, False),
        ]
        for label, src_v, nat_v, use_probe, plan_style, prebuild_plan, strip_legacy in cases:
            with self.subTest(case=label), TemporaryDirectory(prefix=f"BoardGuard-legacy-pos-{label}-") as tmp:
                tmp_dir = Path(tmp)
                meta, project, task_dir, sentinel, _, existing_plan = self._build_legacy_task(
                    tmp_dir,
                    source_val=src_v,
                    native_val=nat_v,
                    use_eda_probe=use_probe,
                    plan_style=plan_style,
                    with_plan=prebuild_plan,
                    with_confirmation=False,
                    strip_to_legacy=strip_legacy,
                )
                orig_project_hashes = compute_manifest(project)
                q1_bytes_before = (task_dir / "01_find_component.json").read_bytes()
                q2_bytes_before = (task_dir / "02_get_attribute.json").read_bytes()
                plan_bytes_before = (task_dir / "03_plan.json").read_bytes() if prebuild_plan else None
                plan_sha_before = existing_plan["plan_sha256"] if existing_plan is not None else None

                if strip_legacy:
                    q2_loaded = json.loads(q2_bytes_before.decode("utf-8"))
                    self.assertNotIn("source_has_value_key", q2_loaded)
                    self.assertNotIn("native_field_present", q2_loaded)

                if not prebuild_plan:
                    if plan_style == "append":
                        active_plan = create_plan_step(task_dir, append_text=" [续写]")["plan"]
                        self.assertEqual(active_plan["target"]["new_value"], "原有说明A [续写]")
                    else:
                        active_plan = create_plan_step(task_dir, new_value="续写整段替换")["plan"]
                        self.assertEqual(active_plan["target"]["new_value"], "续写整段替换")
                else:
                    active_plan = existing_plan

                confirmed = confirm_plan_step(
                    task_dir,
                    confirmed_by="compat_unit_test",
                    expected_plan_sha256=active_plan["plan_sha256"],
                )
                self.assertEqual(confirmed["confirmation"]["plan_sha256"], active_plan["plan_sha256"])
                self.assertTrue((task_dir / "04_contract.json").is_file())
                self.assertTrue((task_dir / "04_confirmation.json").is_file())

                # 已确认的历史计划必须能通过执行前验证并抵达受限执行器与原生写入替身。
                with (
                    mock.patch("boardguard.workflow.session.query_doctor", return_value={}),
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit", wraps=execute_whitelisted_edit) as writer_spy,
                    mock.patch(
                        "boardguard.adapters.easyeda.native_modify_attribute",
                        side_effect=RuntimeError("legacy_control_native_reached"),
                    ) as native_spy,
                ):
                    with self.assertRaises(BoardGuardError) as exec_ctx:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(exec_ctx.exception.code, "EDA_WRITE_FAILED")
                self.assertEqual(writer_spy.call_count, 1)
                self.assertEqual(native_spy.call_count, 1)

                # 兼容核验绝不静默改写磁盘上的查询记录、已有旧计划正文及其 plan_sha256，原工程指纹保持一致。
                self.assertEqual((task_dir / "01_find_component.json").read_bytes(), q1_bytes_before)
                self.assertEqual((task_dir / "02_get_attribute.json").read_bytes(), q2_bytes_before)
                if plan_bytes_before is not None:
                    self.assertEqual((task_dir / "03_plan.json").read_bytes(), plan_bytes_before)
                    self.assertEqual(json.loads((task_dir / "03_plan.json").read_text(encoding="utf-8"))["plan_sha256"], plan_sha_before)
                self.assertEqual(compute_manifest(project), orig_project_hashes)
                self.assertEqual(meta["designator"], "U7")

    # ------------------------------------------------------------------
    # 负例 8.2（1~11, 17）与 8.3：旧版记录值冲突、身份篡改、缺 value 键、原生异常、基线变化、确认篡改
    # ------------------------------------------------------------------
    def test_legacy_nonempty_negative_conflicts_identity_probe_and_tampering_blocked(self):
        def _mut_json(path: Path, fn):
            data = json.loads(path.read_text(encoding="utf-8"))
            fn(data)
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def _remove_value_key_in_project(project: Path, meta: dict):
            sch = project / meta["schematic_path"]
            body = {
                "parentId": meta["component_id"],
                "key": "Description",
                "x": None,
                "y": None,
                "rotation": None,
                "keyVisible": None,
                "valueVisible": None,
                "zIndex": 31,
            }
            with sch.open("a", encoding="utf-8") as handle:
                handle.write(_rec({"type": "ATTR", "ticket": 30, "id": meta["attribute_id"]}, body))

        def _update_sch_value(project: Path, meta: dict, new_text: str):
            sch = project / meta["schematic_path"]
            body = {
                "parentId": meta["component_id"],
                "key": "Description",
                "value": new_text,
                "x": None,
                "y": None,
                "rotation": None,
                "keyVisible": None,
                "valueVisible": None,
                "zIndex": 31,
            }
            with sch.open("a", encoding="utf-8") as handle:
                handle.write(_rec({"type": "ATTR", "ticket": 30, "id": meta["attribute_id"]}, body))

        staged_cases = [
            ("tampered_source_value", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.__setitem__("source_value", "篡改源值"))),
            ("tampered_current_value", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.__setitem__("current_value", "篡改当前值"))),
            ("tampered_native_value", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.__setitem__("native_value", "篡改原生值"))),
            ("deleted_source_value_key", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.pop("source_value", None))),
            ("deleted_native_value_key", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.pop("native_value", None))),
            (
                "replaced_target_component",
                lambda td, p, m: _mut_json(
                    td / "02_get_attribute.json",
                    lambda d: d.update(
                        {
                            "designator": m["other_designator"],
                            "component_id": m["other_component_id"],
                            "attribute_id": m["other_attribute_id"],
                            "attribute_key": ["ATTR", m["other_attribute_id"]],
                        }
                    ),
                ),
            ),
            ("replaced_attribute_id", lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.__setitem__("attribute_id", "wrong-attr-id"))),
            (
                "mismatched_attr_key_and_id",
                lambda td, p, m: _mut_json(td / "02_get_attribute.json", lambda d: d.__setitem__("attribute_key", ["ATTR", "wrong-attr-id"])),
            ),
            ("missing_native_probe_file", lambda td, p, m: (td / "evidence/baseline-probe/baseline-schematic.json").unlink()),
            ("native_probe_ok_false", lambda td, p, m: _mut_json(td / "evidence/baseline-probe/baseline-schematic.json", lambda d: d.__setitem__("ok", False))),
            (
                "native_probe_wrong_sheet_uuid",
                lambda td, p, m: _mut_json(
                    td / "evidence/baseline-probe/baseline-schematic.json",
                    lambda d: d["value"]["document"].__setitem__("uuid", "other-sheet-uuid"),
                ),
            ),
            ("baseline_project_changed", lambda td, p, m: _update_sch_value(p, m, "外部中途修改说明")),
        ]

        expected_log_step = {"plan": "create-plan", "confirm": "confirm-plan", "execute": "execute-and-verify"}
        for stage in ("plan", "confirm", "execute"):
            for label, mutator in staged_cases:
                with self.subTest(stage=stage, case=label), TemporaryDirectory(prefix=f"BoardGuard-lneg-{stage}-{label}-") as tmp:
                    tmp_dir = Path(tmp)
                    meta, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                        tmp_dir,
                        with_plan=(stage != "plan"),
                        with_confirmation=(stage == "execute"),
                        strip_to_legacy=True,
                    )
                    mutator(task_dir, project, meta)
                    project_hashes_before_step = compute_manifest(project)
                    with (
                        mock.patch("boardguard.workflow.session.query_doctor", return_value={}),
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit", wraps=execute_whitelisted_edit) as writer_spy,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            if stage == "plan":
                                create_plan_step(task_dir, append_text=" [不应生成]")
                            elif stage == "confirm":
                                confirm_plan_step(task_dir, confirmed_by="neg_test", expected_plan_sha256=plan["plan_sha256"])
                            else:
                                execute_and_verify_step(task_dir, cli=str(sentinel))
                    self.assertTrue(ctx.exception.message.strip())
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertEqual(native_spy.call_count, 0)
                    self.assertFalse(flag.exists())
                    if stage == "plan":
                        self.assertFalse((task_dir / "03_plan.json").exists())
                    if stage in ("plan", "confirm"):
                        self.assertFalse((task_dir / "04_contract.json").exists())
                        self.assertFalse((task_dir / "04_confirmation.json").exists())
                    self.assertFalse((task_dir / "05_baseline_snapshot").exists())
                    self.assertFalse((task_dir / "05_candidate_copy").exists())
                    self.assertFalse((task_dir / "05_execution.json").exists())
                    self.assertFalse((task_dir / "07_audit_summary.json").exists())
                    self.assertEqual(compute_manifest(project), project_hashes_before_step)
                    logs = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
                    self.assertFalse(logs[-1]["ok"])
                    self.assertEqual(logs[-1]["step"], expected_log_step[stage])
                    self.assertEqual(logs[-1]["error"]["error_code"], ctx.exception.code)

        # 真实工程源记录缺失 value 键（即便同步更新基线指纹且旧版查询与原生读回均非空）-> 仍必须以 MISSING_ATTRIBUTE_VALUE_KEY 拒绝。
        for stage in ("plan", "confirm", "execute"):
            with self.subTest(stage=stage, case="live_source_missing_value_key"), TemporaryDirectory(prefix="BoardGuard-lnokey-") as tmp:
                tmp_dir = Path(tmp)
                meta, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                    tmp_dir,
                    with_plan=(stage != "plan"),
                    with_confirmation=(stage == "execute"),
                    strip_to_legacy=True,
                )
                _remove_value_key_in_project(project, meta)
                # 即使同步刷新基线清单模拟“一开始就缺 value 键的工程”，仍须由实时源记录检查拦下。
                new_manifest = compute_manifest(project)
                _mut_json(task_dir / "00_task.json", lambda d: d.__setitem__("original_hashes_before", new_manifest))
                if plan is not None:
                    plan_obj = json.loads((task_dir / "03_plan.json").read_text(encoding="utf-8"))
                    plan_obj["baseline_files"] = new_manifest
                    body = {
                        k: plan_obj[k]
                        for k in ("plan_version", "operation", "user_task", "project_path", "baseline_files", "target", "allowed_scope")
                    }
                    plan_obj["plan_sha256"] = canonical_sha256(body)
                    (task_dir / "03_plan.json").write_text(json.dumps(plan_obj, ensure_ascii=False), encoding="utf-8")
                    plan = plan_obj
                if stage == "execute":
                    conf_obj = json.loads((task_dir / "04_confirmation.json").read_text(encoding="utf-8"))
                    conf_obj["baseline_files"] = new_manifest
                    conf_obj["plan_sha256"] = plan["plan_sha256"]
                    (task_dir / "04_confirmation.json").write_text(json.dumps(conf_obj, ensure_ascii=False), encoding="utf-8")
                with (
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                    mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                ):
                    with self.assertRaises(BoardGuardError) as ctx:
                        if stage == "plan":
                            create_plan_step(task_dir, append_text=" [不应生成]")
                        elif stage == "confirm":
                            confirm_plan_step(task_dir, confirmed_by="neg_test", expected_plan_sha256=plan["plan_sha256"])
                        else:
                            execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(ctx.exception.code, "MISSING_ATTRIBUTE_VALUE_KEY")
                self.assertEqual(writer_spy.call_count, 0)
                self.assertEqual(native_spy.call_count, 0)
                self.assertFalse(flag.exists())

        # 已确认旧计划、确认记录或冻结契约被篡改 -> 必须在执行前拦截。
        tamper_cases = [
            ("tampered_confirmed_plan", lambda td: _mut_json(td / "03_plan.json", lambda d: d["target"].__setitem__("new_value", "篡改目标")), "PLAN_TAMPERED"),
            ("tampered_confirmation", lambda td: _mut_json(td / "04_confirmation.json", lambda d: d["frozen_target"].__setitem__("new_value", "篡改目标")), "CONFIRMATION_MISMATCH"),
            ("tampered_contract", lambda td: _mut_json(td / "04_contract.json", lambda d: d.__setitem__("after", "篡改目标")), "CONTRACT_TAMPERED"),
        ]
        for label, mutator, expected_code in tamper_cases:
            with self.subTest(case=label), TemporaryDirectory(prefix=f"BoardGuard-ltamper-{label}-") as tmp:
                tmp_dir = Path(tmp)
                _, project, task_dir, sentinel, flag, _ = self._build_legacy_task(
                    tmp_dir, with_plan=True, with_confirmation=True, strip_to_legacy=True
                )
                orig_hashes = compute_manifest(project)
                mutator(task_dir)
                with (
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                    mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                ):
                    with self.assertRaises(BoardGuardError) as ctx:
                        execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(ctx.exception.code, expected_code)
                self.assertEqual(writer_spy.call_count, 0)
                self.assertEqual(native_spy.call_count, 0)
                self.assertFalse(flag.exists())
                self.assertEqual(compute_manifest(project), orig_hashes)

    # ------------------------------------------------------------------
    # 负例 8.2（12~16）：显式错误标志、非法类型、半残缺标志、新版指纹篡改、伪装旧格式绕过首填
    # ------------------------------------------------------------------
    def test_auxiliary_flag_types_modern_markers_and_empty_first_fill_disguise_rejected(self):
        def _mut_q2(td: Path, fn):
            p = td / "02_get_attribute.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            fn(data)
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        # 1. 显式 false、非法数据类型（绝不接受 Python 宽松真值）、半残缺标志
        bad_flag_mutations = [
            ("explicit_source_false", lambda d: d.update({"source_has_value_key": False, "native_field_present": True})),
            ("explicit_native_false", lambda d: d.update({"source_has_value_key": True, "native_field_present": False})),
            ("only_source_flag_present", lambda d: (d.__setitem__("source_has_value_key", True), d.pop("native_field_present", None))),
            ("only_native_flag_present", lambda d: (d.pop("source_has_value_key", None), d.__setitem__("native_field_present", True))),
        ]
        for idx, bad_val in enumerate((None, 0, 1, "true", "false", [], [1], {}, {"ok": True})):
            bad_flag_mutations.append(
                (f"source_invalid_type_{idx}_{type(bad_val).__name__}", lambda d, v=bad_val: d.update({"source_has_value_key": v, "native_field_present": True}))
            )
            bad_flag_mutations.append(
                (f"native_invalid_type_{idx}_{type(bad_val).__name__}", lambda d, v=bad_val: d.update({"source_has_value_key": True, "native_field_present": v}))
            )

        for stage in ("plan", "confirm", "execute"):
            for label, mut_fn in bad_flag_mutations:
                with self.subTest(stage=stage, flag_case=label), TemporaryDirectory(prefix="BoardGuard-badflag-") as tmp:
                    tmp_dir = Path(tmp)
                    _, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                        tmp_dir,
                        with_plan=(stage != "plan"),
                        with_confirmation=(stage == "execute"),
                        strip_to_legacy=True,
                    )
                    orig_hashes = compute_manifest(project)
                    _mut_q2(task_dir, mut_fn)
                    with (
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            if stage == "plan":
                                create_plan_step(task_dir, append_text=" [测试]")
                            elif stage == "confirm":
                                confirm_plan_step(task_dir, confirmed_by="flag_test", expected_plan_sha256=plan["plan_sha256"])
                            else:
                                execute_and_verify_step(task_dir, cli=str(sentinel))
                    self.assertIn(ctx.exception.code, ("QUERY_VALUE_CONFLICT", "EMPTY_VALUE_EVIDENCE_INVALID"))
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertEqual(native_spy.call_count, 0)
                    self.assertFalse(flag.exists())
                    self.assertEqual(compute_manifest(project), orig_hashes)

        # 直接调用 build_plan 时非法类型的辅助标志同样被拦截，不依赖 Python 宽松真值。
        with TemporaryDirectory(prefix="BoardGuard-buildplan-flag-") as tmp:
            tmp_dir = Path(tmp)
            meta, project, task_dir, _, _, _ = self._build_legacy_task(tmp_dir, with_plan=False, strip_to_legacy=False)
            q1 = json.loads((task_dir / "01_find_component.json").read_text(encoding="utf-8"))
            q2_base = json.loads((task_dir / "02_get_attribute.json").read_text(encoding="utf-8"))
            manifest = compute_manifest(project)
            for bad_val in (None, 1, "true", [1], {"a": 1}):
                with self.subTest(direct_build_plan_source=repr(bad_val)):
                    with self.assertRaises(BoardGuardError) as ctx:
                        build_plan("测试", manifest, q1, {**q2_base, "source_has_value_key": bad_val}, append_text=" [x]")
                    self.assertEqual(ctx.exception.code, "INVALID_QUERY_EVIDENCE")
                with self.subTest(direct_build_plan_native=repr(bad_val)):
                    with self.assertRaises(BoardGuardError) as ctx:
                        build_plan("测试", manifest, q1, {**q2_base, "native_field_present": bad_val}, append_text=" [x]")
                    self.assertEqual(ctx.exception.code, "INVALID_QUERY_EVIDENCE")

        # 2. 仅源码模式下若显式写入非 None 的 native_field_present 或错误类型 source_has_value_key -> 拒绝。
        with TemporaryDirectory(prefix="BoardGuard-srconly-flag-") as tmp:
            tmp_dir = Path(tmp)
            _, project, task_dir, _, _, plan = self._build_legacy_task(
                tmp_dir, source_val="仅源码说明", native_val=None, use_eda_probe=False, with_plan=True, strip_to_legacy=True
            )
            for bad_nat in (True, False, 1, "true", []):
                with self.subTest(source_only_bad_native_flag=repr(bad_nat)):
                    _mut_q2(task_dir, lambda d, v=bad_nat: d.update({"source_has_value_key": True, "native_field_present": v}))
                    with self.assertRaises(BoardGuardError) as ctx:
                        confirm_plan_step(task_dir, confirmed_by="src_flag_test", expected_plan_sha256=plan["plan_sha256"])
                    self.assertEqual(ctx.exception.code, "EMPTY_VALUE_EVIDENCE_INVALID")

        # 3. 新版记录的辅助标记或指纹遭到异常删除或篡改 -> 必须拦截（不得借旧版兼容规避）。
        modern_tamper_cases = [
            (
                "modern_strip_both_aux_keep_baseline_sha",
                lambda d: (d.pop("source_has_value_key", None), d.pop("native_field_present", None)),
            ),
            (
                "modern_strip_probe_file_and_sha_keep_baseline_sha",
                lambda d: (d.pop("native_probe_file", None), d.pop("native_probe_sha256", None)),
            ),
            ("modern_strip_probe_sha_only", lambda d: d.pop("native_probe_sha256", None)),
            ("modern_strip_probe_file_only", lambda d: d.pop("native_probe_file", None)),
            ("modern_null_probe_sha", lambda d: d.__setitem__("native_probe_sha256", None)),
            ("modern_wrong_probe_file", lambda d: d.__setitem__("native_probe_file", "evidence/other.json")),
            ("modern_wrong_probe_sha", lambda d: d.__setitem__("native_probe_sha256", "0" * 64)),
            ("modern_null_baseline_sha", lambda d: d.__setitem__("baseline_manifest_sha256", None)),
            ("modern_wrong_baseline_sha", lambda d: d.__setitem__("baseline_manifest_sha256", "f" * 64)),
        ]
        for stage in ("plan", "confirm", "execute"):
            for label, mut_fn in modern_tamper_cases:
                with self.subTest(stage=stage, modern_case=label), TemporaryDirectory(prefix="BoardGuard-modern-tamper-") as tmp:
                    tmp_dir = Path(tmp)
                    _, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                        tmp_dir,
                        with_plan=(stage != "plan"),
                        with_confirmation=(stage == "execute"),
                        strip_to_legacy=False,
                    )
                    orig_hashes = compute_manifest(project)
                    _mut_q2(task_dir, mut_fn)
                    with (
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            if stage == "plan":
                                create_plan_step(task_dir, append_text=" [测试]")
                            elif stage == "confirm":
                                confirm_plan_step(task_dir, confirmed_by="modern_test", expected_plan_sha256=plan["plan_sha256"])
                            else:
                                execute_and_verify_step(task_dir, cli=str(sentinel))
                    self.assertIn(ctx.exception.code, ("QUERY_VALUE_CONFLICT", "EMPTY_VALUE_EVIDENCE_INVALID"))
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertEqual(native_spy.call_count, 0)
                    self.assertFalse(flag.exists())
                    self.assertEqual(compute_manifest(project), orig_hashes)

        # 新版已生成带 native_probe_sha256 的计划后，即使删光 02_get_attribute.json 全部 5 个新版字段，confirm/execute 仍须拒绝。
        for stage in ("confirm", "execute"):
            with self.subTest(stage=stage, modern_case="strip_all_5_modern_fields_after_plan"), TemporaryDirectory(prefix="BoardGuard-strip5-") as tmp:
                tmp_dir = Path(tmp)
                _, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                    tmp_dir, with_plan=True, with_confirmation=(stage == "execute"), strip_to_legacy=False
                )
                self.assertIn("native_probe_sha256", plan["target"])
                _mut_q2(
                    task_dir,
                    lambda d: [
                        d.pop(k, None)
                        for k in (
                            "source_has_value_key",
                            "native_field_present",
                            "baseline_manifest_sha256",
                            "native_probe_file",
                            "native_probe_sha256",
                        )
                    ],
                )
                with (
                    mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                    mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                ):
                    with self.assertRaises(BoardGuardError) as ctx:
                        if stage == "confirm":
                            confirm_plan_step(task_dir, confirmed_by="strip5_test", expected_plan_sha256=plan["plan_sha256"])
                        else:
                            execute_and_verify_step(task_dir, cli=str(sentinel))
                self.assertEqual(ctx.exception.code, "EMPTY_VALUE_EVIDENCE_INVALID")
                self.assertEqual(writer_spy.call_count, 0)
                self.assertEqual(native_spy.call_count, 0)
                self.assertFalse(flag.exists())

        # 4. 伪装旧格式尝试绕过已有空白 Description 首次填写证据要求 -> 任何阶段一律拒绝。
        disguise_modes = [
            (
                "strip_aux_flags_on_empty_first_fill",
                lambda d: (d.pop("source_has_value_key", None), d.pop("native_field_present", None)),
            ),
            (
                "strip_all_5_modern_fields_on_empty_first_fill",
                lambda d: [
                    d.pop(k, None)
                    for k in (
                        "source_has_value_key",
                        "native_field_present",
                        "baseline_manifest_sha256",
                        "native_probe_file",
                        "native_probe_sha256",
                    )
                ],
            ),
            (
                "disguise_empty_as_legacy_nonempty",
                lambda d: (
                    [
                        d.pop(k, None)
                        for k in (
                            "source_has_value_key",
                            "native_field_present",
                            "baseline_manifest_sha256",
                            "native_probe_file",
                            "native_probe_sha256",
                        )
                    ],
                    d.__setitem__("current_value", "伪装非空说明"),
                ),
            ),
        ]
        for stage in ("plan", "confirm", "execute"):
            for label, mut_fn in disguise_modes:
                with self.subTest(stage=stage, disguise=label), TemporaryDirectory(prefix="BoardGuard-disguise-") as tmp:
                    tmp_dir = Path(tmp)
                    _, project, task_dir, sentinel, flag, plan = self._build_legacy_task(
                        tmp_dir,
                        source_val="",
                        native_val="",
                        use_eda_probe=True,
                        with_plan=(stage != "plan"),
                        with_confirmation=(stage == "execute"),
                        strip_to_legacy=False,
                    )
                    orig_hashes = compute_manifest(project)
                    _mut_q2(task_dir, mut_fn)
                    with (
                        mock.patch("boardguard.workflow.session.execute_whitelisted_edit") as writer_spy,
                        mock.patch("boardguard.adapters.easyeda.native_modify_attribute") as native_spy,
                    ):
                        with self.assertRaises(BoardGuardError) as ctx:
                            if stage == "plan":
                                create_plan_step(task_dir, append_text="首次填写文本")
                            elif stage == "confirm":
                                confirm_plan_step(task_dir, confirmed_by="disguise_test", expected_plan_sha256=plan["plan_sha256"])
                            else:
                                execute_and_verify_step(task_dir, cli=str(sentinel))
                    self.assertEqual(ctx.exception.code, "EMPTY_VALUE_EVIDENCE_INVALID")
                    self.assertEqual(writer_spy.call_count, 0)
                    self.assertEqual(native_spy.call_count, 0)
                    self.assertFalse(flag.exists())
                    self.assertEqual(compute_manifest(project), orig_hashes)
                    logs = json.loads((task_dir / "tool_calls.json").read_text(encoding="utf-8"))
                    self.assertFalse(logs[-1]["ok"])
                    self.assertEqual(logs[-1]["error"]["error_code"], "EMPTY_VALUE_EVIDENCE_INVALID")


if __name__ == "__main__":
    unittest.main()
