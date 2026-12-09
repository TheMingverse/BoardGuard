"""BoardGuard A 阶段共用命令行工具（供 Codex Skill 与后续 B 桌面端共用核心）。"""

import argparse
import json
from pathlib import Path
import sys

from boardguard.adapters.easyeda import read_schematic_probe, resolve_cli
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import find_component, get_component_attribute
from boardguard.workflow.session import (
    confirm_plan_step,
    create_plan_step,
    execute_and_verify_step,
    find_component_step,
    get_attribute_step,
    get_task_status,
    init_task,
)


def _emit(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -B -X utf8 -m boardguard",
        description="BoardGuard A 阶段受控改版与独立验收命令行工具（首版写入仅支持原理图 Description 说明字段）。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-task", help="初始化受控改版任务目录并记录原件指纹")
    p_init.add_argument("--project", type=Path, required=True, help="本地 .eprj3 工程目录")
    p_init.add_argument("--task", required=True, help="用户原始自然语言改版要求")
    p_init.add_argument("--model", default="unspecified", help="真实模型标识（供审计留档）")
    p_init.add_argument("--task-dir", type=Path, default=None, help="可选任务目录，默认写入运行归档新目录")
    p_init.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")

    p_find = sub.add_parser("find-component", help="只读查询 1：按位号查找原理图器件")
    find_target = p_find.add_mutually_exclusive_group(required=True)
    find_target.add_argument("--task-dir", type=Path, help="已初始化的任务目录（推荐，自动留存查询日志）")
    find_target.add_argument("--project", type=Path, help="无状态直接查询指定的本地工程目录")
    p_find.add_argument("--designator", required=True, help="器件位号，例如 R6 或 U2")

    p_attr = sub.add_parser("get-attribute", help="只读查询 2：按器件 ID 查询指定属性与当前值")
    attr_target = p_attr.add_mutually_exclusive_group(required=True)
    attr_target.add_argument("--task-dir", type=Path, help="已初始化的任务目录（推荐，自动留存查询日志）")
    attr_target.add_argument("--project", type=Path, help="无状态直接查询指定的本地工程目录")
    p_attr.add_argument("--component-id", required=True, help="第一步 find-component 返回的 component_id")
    p_attr.add_argument("--field", required=True, help="要查询的属性名，例如 Description")
    p_attr.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    p_attr.add_argument("--no-eda-probe", action="store_true", help="仅读取原理图源记录，不调用嘉立创核对网表（仅离线测试用）")

    p_plan = sub.add_parser("create-plan", help="根据两次查询结果生成待用户确认的结构化修改计划")
    p_plan.add_argument("--task-dir", type=Path, required=True, help="任务目录")
    plan_value_group = p_plan.add_mutually_exclusive_group(required=True)
    plan_value_group.add_argument("--new-value", default=None, help="目标属性完整新值（替换整条说明）")
    plan_value_group.add_argument("--append-text", default=None, help="在当前说明末尾原样追加的文本（追加说明模式）")
    p_plan.add_argument("--operation", default="update_schematic_description", help="白名单操作名（首版仅支持 update_schematic_description）")

    p_confirm = sub.add_parser("confirm-plan", help="记录用户确认并冻结独立验收规则")
    p_confirm.add_argument("--task-dir", type=Path, required=True, help="任务目录")
    p_confirm.add_argument("--confirmed-by", required=True, help="确认方标识，例如 user")
    p_confirm.add_argument("--note", default="", help="确认说明")
    p_confirm.add_argument("--plan-sha256", default=None, help="期望确认的计划 SHA-256（建议传入以防确认旧计划）")

    p_exec = sub.add_parser("execute-and-verify", help="核对冻结契约，在独立副本调用嘉立创修改保存，并独立重开验收")
    p_exec.add_argument("--task-dir", type=Path, required=True, help="任务目录")
    p_exec.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")

    p_status = sub.add_parser("status", help="查看任务目录当前状态与证据文件")
    p_status.add_argument("--task-dir", type=Path, required=True, help="任务目录")

    return parser


def main(argv=None):
    parser = build_parser()
    options = parser.parse_args(argv)
    try:
        if options.command == "init-task":
            result = init_task(
                project_path=options.project,
                user_task=options.task,
                model_id=options.model,
                task_dir=options.task_dir,
                cli=options.cli,
            )
            _emit(result)
            return 0

        if options.command == "find-component":
            if options.task_dir is not None:
                result = find_component_step(options.task_dir, options.designator)
            else:
                result = {"ok": True, "result": find_component(options.project, options.designator)}
            _emit(result)
            return 0

        if options.command == "get-attribute":
            if options.task_dir is not None:
                result = get_attribute_step(
                    options.task_dir,
                    component_id=options.component_id,
                    field=options.field,
                    cli=options.cli,
                    use_eda_probe=not options.no_eda_probe,
                )
            else:
                probe = None
                if not options.no_eda_probe:
                    from tempfile import TemporaryDirectory

                    resolved_cli = resolve_cli(options.cli)
                    with TemporaryDirectory(prefix="BoardGuard-attr-probe-") as tmp:
                        probe = read_schematic_probe(resolved_cli, options.project, Path(tmp), label="baseline")
                result = {
                    "ok": True,
                    "result": get_component_attribute(options.project, options.component_id, options.field, probe=probe),
                }
            _emit(result)
            return 0

        if options.command == "create-plan":
            result = create_plan_step(
                task_dir=options.task_dir,
                new_value=options.new_value,
                operation=options.operation,
                append_text=options.append_text,
            )
            _emit(result)
            return 0

        if options.command == "confirm-plan":
            result = confirm_plan_step(
                task_dir=options.task_dir,
                confirmed_by=options.confirmed_by,
                note=options.note,
                expected_plan_sha256=options.plan_sha256,
            )
            _emit(result)
            return 0

        if options.command == "execute-and-verify":
            result = execute_and_verify_step(task_dir=options.task_dir, cli=options.cli)
            _emit(result)
            status = result["overall_status"]
            return 0 if status == "PASS" else (1 if status == "FAIL" else 2)

        if options.command == "status":
            result = get_task_status(options.task_dir)
            _emit(result)
            return 0

        raise BoardGuardError("UNKNOWN_COMMAND", f"未知子命令: {options.command}", exit_code=2)
    except BoardGuardError as exc:
        _emit(exc.to_dict())
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
