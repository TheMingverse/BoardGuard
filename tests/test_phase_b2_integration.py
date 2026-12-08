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
    suffix = " [BoardGuard B2 桌面联调]"
    user_task = f"只把原理图器件 {designator} 的说明字段（Description）末尾追加 {suffix}，其他内容保持原样。"
    sim_client = SimulatedB2ModelClient(designator=designator, suffix=suffix)

    def _sim_planner(*, project_input, user_task, api_key, env, cli, on_progress):
        return run_desktop_planning(
            project_input=project_input,
            user_task=user_task,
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

        # 1. 从桌面生成待确认计划（真实嘉立创读回 + 明确标注的模拟模型 3 轮请求）
        assert app.start_planning(), "未能启动规划任务"
        _wait_idle(root, app)
        assert app.plan_status_var.get() == "等待确认", f"计划状态异常: {app.plan_status_var.get()}"
        assert str(app.confirm_btn.cget("state")) == "normal", "确认执行按钮未启用"
        assert len(sim_client.seen_requests) == 3, f"模型请求轮数异常: {len(sim_client.seen_requests)}"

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
        confirmation = read_json(task_dir / "04_confirmation.json")

        # 3. T6 候选通过后被替换拦截验证（在独立克隆目录执行，保持主任务目录完好无损）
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

        t6_interceptions = read_json(t6_dir / "08_delivery_interceptions.json")
        checks = {
            "model_is_explicitly_simulated": sim_client.provider == "simulated-b2-integration",
            "model_requests_strictly_three": len(sim_client.seen_requests) == 3,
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
            "t6_blocked_before_eda_open": (not sentinel_flag.exists())
            and len(t6_interceptions) == 1
            and t6_interceptions[0]["reason"] == "CANDIDATE_TAMPERED"
            and t6_interceptions[0]["changed_files"] == ["pcb/PCB1.epcb2"]
            and t6_interceptions[0]["eda_open_invoked"] is False,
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
                "old_value": plan["target"]["current_value"],
                "new_value": plan["target"]["new_value"],
                "plan_sha256": plan["plan_sha256"],
                "model_request_count": len(sim_client.seen_requests),
                "task_dir": str(task_dir),
                "audit_summary": str(task_dir / "07_audit_summary.json"),
                "verification_report": audit["verification"]["report_path"],
                "t6_interception_dir": str(t6_dir),
                "t6_interception_record": str(t6_dir / "08_delivery_interceptions.json"),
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
