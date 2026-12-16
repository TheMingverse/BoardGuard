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
from boardguard.workflow.review import format_standalone_review_result  # noqa: E402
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
            init_task(proj_nonempty, "追加备注", task_dir=task1)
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
                    init_task(proj_inh, "在继承说明末尾追加备注", task_dir=task2)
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
                    initial_task="首次填写 R2 说明",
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
                    init_task(p_null, "首次填写 R2", task_dir=t_dir)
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
            init_task(p_nokey, "首次填写 R2", task_dir=t_nokey)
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
                    init_task(p_ws, "首次填写 R2", task_dir=t_ws)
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
            init_task(project, "首次填写 R2", task_dir=t_ok)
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


if __name__ == "__main__":
    unittest.main()
