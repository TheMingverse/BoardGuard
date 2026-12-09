"""BoardGuard B2 模拟模型 + 真实嘉立创EDA 桌面联调与 T6 候选替换拦截验证脚本。

说明：本脚本使用明确标注的模拟模型响应（不消耗真实 DeepSeek API，也不替代正式 T7-B 真实模型验收），
验证桌面窗口「生成计划 -> 等待确认 -> 点击确认执行 -> 真实嘉立创改图保存重开独立验收 -> 候选交付与 T6 替换拦截」。
"""

import argparse
import ctypes
from datetime import datetime
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import tkinter as tk
import zlib

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CORE_TOOLS = REPO_ROOT / "核心工具"
if str(CORE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CORE_TOOLS))

from boardguard.adapters.easyeda import open_project_in_gui, resolve_cli  # noqa: E402
from boardguard.core.project import compute_manifest  # noqa: E402
from boardguard.desktop.app import BoardGuardDesktopApp, _enable_windows_dpi_awareness  # noqa: E402
from boardguard.workflow.planner import run_desktop_planning  # noqa: E402
from tests.test_phase_a_unit import _make_verified_cli_sentinel  # noqa: E402
from 复跑公开样例 import (  # noqa: E402
    ARCHIVE,
    MANIFEST_PATH,
    download_official_sample,
    materialize_sample,
    verify_local_sample,
)
from 独立验收 import read_json, write_json  # noqa: E402


class SimulatedB2ModelClient:
    """明确标注的模拟模型客户端：按真实工具返回动态发起 3 轮请求，不写死内部 ID 或旧值。"""

    provider = "simulated-b2-integration"
    endpoint = "simulated://boardguard-b2-integration"
    credential_source = "simulated_model_no_api_key"

    def __init__(self, designator, suffix):
        self.model = "deepseek-flash(simulated)"
        self.designator = designator
        self.suffix = suffix
        self.seen_requests = []

    def chat_completions(self, messages, tools):
        self.seen_requests.append(
            {
                "round": len(self.seen_requests) + 1,
                "message_count": len(messages),
                "tool_names": [t["function"]["name"] for t in tools],
            }
        )
        round_no = len(self.seen_requests)
        if round_no == 1:
            return self._tool_call(
                "sim_call_1",
                "find_component",
                {"designator": self.designator},
                response_id="sim-b2-resp-1",
            )
        if round_no == 2:
            last_tool = json.loads(messages[-1]["content"])
            component_id = last_tool["component_id"]
            return self._tool_call(
                "sim_call_2",
                "get_attribute",
                {"component_id": component_id, "field": "Description"},
                response_id="sim-b2-resp-2",
            )
        if round_no == 3:
            offered = [t["function"]["name"] for t in tools]
            if "propose_description_append" in offered:
                return self._tool_call(
                    "sim_call_3",
                    "propose_description_append",
                    {"suffix": self.suffix},
                    response_id="sim-b2-resp-3",
                )
            last_tool = json.loads(messages[-1]["content"])
            current_value = last_tool["current_value"]
            return self._tool_call(
                "sim_call_3",
                "propose_description",
                {"new_value": current_value + self.suffix},
                response_id="sim-b2-resp-3",
            )
        raise AssertionError(f"模拟模型收到超出预期的第 {round_no} 轮请求")

    def _tool_call(self, call_id, name, args_dict, *, response_id):
        return {
            "request_model": self.model,
            "response_model": self.model,
            "response_id": response_id,
            "finish_reason": "tool_calls",
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args_dict, ensure_ascii=False),
                        },
                    }
                ],
            },
        }


def _wait_idle(root, app, timeout=240.0):
    deadline = time.time() + timeout
    while app._running and time.time() < deadline:
        root.update()
        time.sleep(0.05)
    root.update_idletasks()
    root.update()
    if app._running:
        raise TimeoutError("桌面后台任务超时未完成")


def _encode_png_rgb(width, height, rgb_bytes):
    def _chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgb_bytes[start : start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
        + _chunk(b"IEND", b"")
    )


def _capture_tk_window_png(root, output_path):
    """使用 Win32 PrintWindow (PW_RENDERFULLCONTENT) 截取真实桌面窗口。"""
    root.update_idletasks()
    root.update()
    time.sleep(0.15)
    root.update()

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_int32),
            ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]

    rect = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = max(1, rect.right - rect.left)
    height = max(1, rect.bottom - rect.top)

    hdc_window = user32.GetWindowDC(hwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        ok = user32.PrintWindow(hwnd, hdc_mem, 2)
        if not ok:
            ok = user32.PrintWindow(hwnd, hdc_mem, 0)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0

        buf = ctypes.create_string_buffer(width * height * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), 0)
        raw_bgra = buf.raw
        rgb = bytearray(width * height * 3)
        rgb[0::3] = raw_bgra[2::4]
        rgb[1::3] = raw_bgra[1::4]
        rgb[2::3] = raw_bgra[0::4]
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_encode_png_rgb(width, height, bytes(rgb)))
        return {"path": str(output_path), "width": width, "height": height, "print_window_ok": bool(ok)}
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_window)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=None, help="嘉立创专业版 CLI 路径，默认从 PATH 查找")
    parser.add_argument("--sample-dir", type=Path, default=None, help="已下载的同版本公开电子徽章样例目录")
    parser.add_argument("--designator", default="C2", help="联调目标位号（默认 C2，避开历史 U2/R1/C1/R2）")
    parser.add_argument("--capture-screenshots", action="store_true", help="保存真实桌面窗口实机截图")
    options = parser.parse_args()

    manifest = read_json(MANIFEST_PATH)
    expected_files = manifest["files"]
    if options.sample_dir is not None:
        loaded = verify_local_sample(options.sample_dir, expected_files)
    else:
        loaded = download_official_sample(manifest)
    cli = resolve_cli(options.cli)

    run_dir = ARCHIVE / ("B2桌面联调-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    run_dir.mkdir(parents=True)
    original_project = run_dir / "公开样例原件"
    materialize_sample(original_project, loaded, expected_files)
    original_before = compute_manifest(original_project)
    eprj_path = next(original_project.glob("*.eprj3"))

    task_dir = run_dir / "任务证据"
    screenshot_dir = run_dir / "实机截图"
    screenshots = {}
    print(run_dir, flush=True)

    designator = options.designator
    suffix = " [BoardGuard 追加保护验证]"
    user_task = f"只在原理图器件 {designator} 的说明字段（Description）末尾追加{suffix}，其他内容保持原样。"
    sim_client = SimulatedB2ModelClient(designator=designator, suffix=suffix)

    def _sim_planner(*, project_input, user_task, edit_mode="append", api_key, env, cli, on_progress):
        return run_desktop_planning(
            project_input=project_input,
            user_task=user_task,
            edit_mode=edit_mode,
            model_client=sim_client,
            cli=cli,
            task_dir=task_dir,
            use_eda_probe=True,
            on_progress=on_progress,
        )

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    if not options.capture_screenshots:
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
    try:
        app = BoardGuardDesktopApp(
            root,
            initial_project=str(eprj_path),
            initial_task=user_task,
            cli=cli,
            planner_fn=_sim_planner,
            env={},
        )
        root.update_idletasks()
        root.update()

        # 1. 从桌面生成待确认计划（默认追加模式 + 真实嘉立创读回 + 明确标注的模拟模型 3 轮请求）
        assert app.edit_mode_var.get() == "append", f"默认模式应为 append，实际为: {app.edit_mode_var.get()}"
        assert app.start_planning(), "未能启动规划任务"
        _wait_idle(root, app)
        assert app.plan_status_var.get() == "等待确认", f"计划状态异常: {app.plan_status_var.get()}"
        assert app.plan_mode_var.get() == "追加说明", f"计划模式展示异常: {app.plan_mode_var.get()}"
        assert str(app.confirm_btn.cget("state")) == "normal", "确认执行按钮未启用"
        assert len(sim_client.seen_requests) == 3, f"模型请求轮数异常: {len(sim_client.seen_requests)}"
        for req_meta in sim_client.seen_requests:
            assert req_meta["tool_names"] == ["find_component", "get_attribute", "propose_description_append"], (
                f"追加模式暴露工具不符: {req_meta['tool_names']}"
            )
        hl_ranges = app.new_value_text.tag_ranges("appended_highlight")
        assert len(hl_ranges) == 2, f"拟改值缺少新增高亮区间: {hl_ranges}"
        highlighted_text = app.new_value_text.get(hl_ranges[0], hl_ranges[1])
        assert highlighted_text == suffix, f"高亮文本应精确等于后缀 {suffix!r}，实际为 {highlighted_text!r}"
        assert app.new_value_text.get("1.0", hl_ranges[0]) == app.old_value_text.get("1.0", "end-1c"), (
            "高亮前文本应精确等于原文"
        )

        if options.capture_screenshots:
            root.deiconify()
            root.lift()
            screenshots["awaiting_confirm_default"] = _capture_tk_window_png(
                root, screenshot_dir / "01_等待确认_默认窗口.png"
            )
            root.geometry("920x668")
            root.update_idletasks()
            root.update()
            screenshots["awaiting_confirm_920x668"] = _capture_tk_window_png(
                root, screenshot_dir / "02_等待确认_920x668小窗口.png"
            )
            app._fit_window_geometry()
            root.update_idletasks()
            root.update()

        # 2. 点击「确认执行」-> 冻结契约 -> 真实嘉立创修改独立副本、保存、关闭、独立重开验收
        assert app.confirm_and_execute(), "确认执行触发失败"
        _wait_idle(root, app)

        assert app.plan_status_var.get() == "验收通过", f"验收状态异常: {app.plan_status_var.get()} / {app.progress_detail_var.get()}"
        assert str(app.open_candidate_btn.cget("state")) == "normal", "打开候选工程按钮未启用"
        assert str(app.view_report_btn.cget("state")) == "normal", "查看验收报告按钮未启用"
        assert str(app.open_dir_btn.cget("state")) == "normal", "打开证据目录按钮未启用"
        assert len(sim_client.seen_requests) == 3, f"确认执行后不应再调用模型，当前次数: {len(sim_client.seen_requests)}"

        if options.capture_screenshots:
            root.lift()
            screenshots["verified_pass_default"] = _capture_tk_window_png(
                root, screenshot_dir / "03_验收通过_默认窗口.png"
            )
            root.geometry("920x668")
            root.update_idletasks()
            root.update()
            app.scroll_to_verification_result()
            root.update_idletasks()
            root.update()
            screenshots["verified_pass_920x668"] = _capture_tk_window_png(
                root, screenshot_dir / "04_验收通过_920x668小窗口.png"
            )
            app._fit_window_geometry()
            root.update_idletasks()
            root.update()

        original_after = compute_manifest(original_project)
        assert original_after == original_before == expected_files, "原件在 B2 联调过程中发生变化"

        audit = read_json(task_dir / "07_audit_summary.json")
        plan = read_json(task_dir / "03_plan.json")
        plan_summary = read_json(task_dir / "03_desktop_plan_summary.json")
        confirmation = read_json(task_dir / "04_confirmation.json")

        # 2.5 正常可视打开合格候选工程：通过桌面按钮真实调用 lceda-pro open --headless false 并核验会话与路径
        assert app.open_candidate_project(), "点击打开候选工程未能启动"
        _wait_idle(root, app)
        assert app.stage_badge_var.get() == "验收通过", f"真实可视打开失败: {app.stage_badge_var.get()} / {app.progress_detail_var.get()}"
        open_log_path = task_dir / "08_delivery_open_evidence" / "open-candidate.json"
        open_exit_path = task_dir / "08_delivery_open_evidence" / "open-candidate.exit.txt"
        assert open_log_path.is_file(), "缺少 open-candidate.json 真实打开日志"
        open_payload = read_json(open_log_path)
        candidate_eprj = next((task_dir / "05_candidate_copy").glob("*.eprj3")).resolve()
        open_val = open_payload.get("value") or {}
        opened_session_id = open_val.get("sessionId")
        assert open_payload.get("ok") is True, f"真实打开响应 ok 非 true: {open_payload}"
        assert isinstance(opened_session_id, str) and opened_session_id.strip(), f"缺少 sessionId: {open_payload}"
        assert open_val.get("headless") is False, f"真实打开响应非可视窗口: {open_payload}"
        assert Path(open_val["path"]).resolve() == candidate_eprj, f"打开路径不符: {open_val}"

        # 关闭本次测试打开的可视会话以保持本地客户端干净（原 open-candidate.json 日志保持不变）。
        close_proc = subprocess.run(
            [cli, "session", "close", "--session", opened_session_id, "--destroy", "true"],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        (task_dir / "08_delivery_open_evidence" / "cleanup-close.json").write_text(
            close_proc.stdout or "", encoding="utf-8"
        )
        assert compute_manifest(original_project) == expected_files, "真实打开候选后原件指纹发生变化"

        # 3A. T6 仅改候选文件拦截验证（在独立克隆目录执行，保持主任务目录完好无损）
        t6_dir = run_dir / "T6候选替换拦截测试"
        shutil.copytree(task_dir, t6_dir)
        t6_report_path = t6_dir / "06_verification" / "验收报告.json"
        t6_candidate_dir = t6_dir / "05_candidate_copy"
        t6_report_before = t6_report_path.read_bytes()

        # 篡改克隆候选中的受保护 PCB 文件
        t6_pcb = t6_candidate_dir / "pcb" / "PCB1.epcb2"
        t6_pcb.write_text(t6_pcb.read_text(encoding="utf-8") + "\n", encoding="utf-8")

        sentinel_dir = run_dir / "T6哨兵CLI"
        sentinel_dir.mkdir(parents=True, exist_ok=True)
        sentinel_cli, sentinel_flag = _make_verified_cli_sentinel(sentinel_dir)
        t6_audit = json.loads(json.dumps(audit, ensure_ascii=False))
        t6_audit["task_dir"] = str(t6_dir)
        t6_audit["candidate_path"] = str(t6_candidate_dir)
        t6_audit["verification"]["report_path"] = str(t6_report_path)

        app.cli = str(sentinel_cli)
        app.open_candidate_fn = open_project_in_gui
        app._current_task_dir = str(t6_dir)
        app._current_report_path = str(t6_report_path)
        app._last_audit_summary = t6_audit
        app._delivery_blocked = False
        app.evidence_dir_var.set(str(t6_dir))
        app._sync_action_buttons()

        assert app.open_candidate_project(), "T6 打开候选调用未能启动"
        _wait_idle(root, app)

        assert not sentinel_flag.exists(), "T6 拦截失败：哨兵嘉立创 CLI 竟然被调用了！"
        assert app.stage_badge_var.get() == "已阻止打开", f"T6 状态徽章异常: {app.stage_badge_var.get()}"
        assert "候选已变化，需要重新验收" in app.progress_detail_var.get()
        assert str(app.open_candidate_btn.cget("state")) == "disabled", "T6 拦截后打开候选按钮未禁用"
        assert str(app.view_report_btn.cget("state")) == "normal", "T6 拦截后应继续允许查看原报告"
        assert t6_report_path.read_bytes() == t6_report_before, "T6 拦截不应修改原验收报告"

        if options.capture_screenshots:
            root.lift()
            screenshots["t6_delivery_blocked_default"] = _capture_tk_window_png(
                root, screenshot_dir / "05_T6候选替换拦截_默认窗口.png"
            )

        # 3B. T6-B 同时篡改候选文件与报告中的 candidate_files -> 必须以 DELIVERY_REPORT_MISMATCH 拦截
        t6b_dir = run_dir / "T6B候选与报告同改拦截测试"
        shutil.copytree(task_dir, t6b_dir)
        t6b_report_path = t6b_dir / "06_verification" / "验收报告.json"
        t6b_candidate_dir = t6b_dir / "05_candidate_copy"
        t6b_pcb = t6b_candidate_dir / "pcb" / "PCB1.epcb2"
        t6b_pcb.write_text(t6b_pcb.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        t6b_new_hashes = compute_manifest(t6b_candidate_dir)
        t6b_report_obj = read_json(t6b_report_path)
        t6b_report_obj["candidate_files"] = t6b_new_hashes
        write_json(t6b_report_path, t6b_report_obj)
        t6b_report_before = t6b_report_path.read_bytes()

        t6b_audit = json.loads(json.dumps(audit, ensure_ascii=False))
        t6b_audit["task_dir"] = str(t6b_dir)
        t6b_audit["candidate_path"] = str(t6b_candidate_dir)
        t6b_audit["verification"]["report_path"] = str(t6b_report_path)

        app._current_task_dir = str(t6b_dir)
        app._current_report_path = str(t6b_report_path)
        app._last_audit_summary = t6b_audit
        app._delivery_blocked = False
        app.evidence_dir_var.set(str(t6b_dir))
        app._sync_action_buttons()

        assert app.open_candidate_project(), "T6-B 打开候选调用未能启动"
        _wait_idle(root, app)

        assert not sentinel_flag.exists(), "T6-B 拦截失败：哨兵嘉立创 CLI 竟然被调用了！"
        assert app.stage_badge_var.get() == "已阻止打开", f"T6-B 状态徽章异常: {app.stage_badge_var.get()}"
        assert "DELIVERY_REPORT_MISMATCH" in app.progress_detail_var.get()
        assert str(app.open_candidate_btn.cget("state")) == "disabled", "T6-B 拦截后打开候选按钮未禁用"
        assert str(app.view_report_btn.cget("state")) == "normal", "T6-B 拦截后应继续允许查看报告"
        assert t6b_report_path.read_bytes() == t6b_report_before, "T6-B 拦截不应修改磁盘报告"

        t6_interceptions = read_json(t6_dir / "08_delivery_interceptions.json")
        t6b_interceptions = read_json(t6b_dir / "08_delivery_interceptions.json")
        checks = {
            "model_is_explicitly_simulated": sim_client.provider == "simulated-b2-integration",
            "model_requests_strictly_three": len(sim_client.seen_requests) == 3,
            "append_mode_tools_isolated": all(
                r["tool_names"] == ["find_component", "get_attribute", "propose_description_append"]
                for r in sim_client.seen_requests
            ),
            "append_plan_concatenates_verbatim": plan["target"].get("edit_mode") == "append"
            and plan["target"].get("append_text") == suffix
            and plan["target"]["new_value"] == plan["target"]["current_value"] + suffix
            and plan_summary.get("edit_mode") == "append"
            and plan_summary.get("append_text") == suffix,
            "desktop_highlights_only_appended_suffix": highlighted_text == suffix,
            "confirmed_from_desktop_button": confirmation["confirmed_by"] == "desktop_user"
            and "确认执行" in confirmation["confirmation_note"]
            and confirmation["plan_sha256"] == plan["plan_sha256"],
            "overall_pass": audit["overall_status"] == "PASS",
            "verification_pass": audit["verification"]["status"] == "PASS",
            "verification_exit_zero": audit["verification"]["exit_code"] == 0,
            "target_reached": audit["verification"]["target"]["actual"] == plan["target"]["new_value"],
            "no_unapproved_changes": audit["verification"]["unapproved_native_changes"] == {},
            "no_protected_file_changes": audit["verification"]["changed_protected_files"] == [],
            "no_new_drc_issues": audit["verification"]["new_schematic_drc_issues"] == [],
            "native_write_saved": audit["native_write"]["invoke_result"] == {"ok": True, "saved": True},
            "original_preserved": audit["original_preserved"] is True and original_after == expected_files,
            "candidate_matches_report": audit["candidate_matches_verified_report"] is True,
            "real_gui_open_verified": open_payload.get("ok") is True
            and bool(opened_session_id)
            and open_val.get("headless") is False
            and Path(open_val["path"]).resolve() == candidate_eprj,
            "t6_blocked_before_eda_open": (not sentinel_flag.exists())
            and len(t6_interceptions) == 1
            and t6_interceptions[0]["reason"] == "CANDIDATE_TAMPERED"
            and t6_interceptions[0]["changed_files"] == ["pcb/PCB1.epcb2"]
            and t6_interceptions[0]["eda_open_invoked"] is False,
            "t6b_both_tampered_blocked_before_eda_open": (not sentinel_flag.exists())
            and len(t6b_interceptions) == 1
            and t6b_interceptions[0]["reason"] == "DELIVERY_REPORT_MISMATCH"
            and t6b_interceptions[0]["changed_files"] == ["pcb/PCB1.epcb2"]
            and t6b_interceptions[0]["live_diff_files"] == ["pcb/PCB1.epcb2"]
            and t6b_interceptions[0]["eda_open_invoked"] is False,
        }
        passed = all(checks.values())
        summary_path = run_dir / "B2桌面联调汇总.json"
        write_json(
            summary_path,
            {
                "passed": passed,
                "model_mode": "SIMULATED_MODEL_WITH_REAL_EASYEDA",
                "t7_b_note": "本记录使用模拟模型联调真实嘉立创EDA，正式 T7-B 仍需由 Key 持有人使用真实 deepseek-flash 单独实测。",
                "designator": designator,
                "edit_mode": plan["target"].get("edit_mode"),
                "append_text": plan["target"].get("append_text"),
                "old_value": plan["target"]["current_value"],
                "new_value": plan["target"]["new_value"],
                "highlighted_text": highlighted_text,
                "plan_sha256": plan["plan_sha256"],
                "model_request_count": len(sim_client.seen_requests),
                "task_dir": str(task_dir),
                "audit_summary": str(task_dir / "07_audit_summary.json"),
                "verification_report": audit["verification"]["report_path"],
                "real_open_evidence_log": str(open_log_path),
                "real_open_exit_log": str(open_exit_path),
                "real_open_session_id": opened_session_id,
                "real_open_path": open_val.get("path"),
                "real_open_headless": open_val.get("headless"),
                "t6_interception_dir": str(t6_dir),
                "t6_interception_record": str(t6_dir / "08_delivery_interceptions.json"),
                "t6b_interception_dir": str(t6b_dir),
                "t6b_interception_record": str(t6b_dir / "08_delivery_interceptions.json"),
                "screenshots": screenshots,
                "checks": checks,
            },
        )
        print(f"{'PASS' if passed else 'FAIL'}  {summary_path}", flush=True)
        return 0 if passed else 1
    finally:
        if root.winfo_exists():
            root.destroy()


if __name__ == "__main__":
    raise SystemExit(main())
