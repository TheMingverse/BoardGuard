---
name: boardguard
description: 对本地嘉立创EDA（EasyEDA）单板单页 .eprj3 工程执行受控改版与独立验收。仅通过白名单工具完成两步只读查询、结构化计划确认、独立副本修改保存和重开复验，首个受支持写入操作为原理图实例的 Description 说明字段。
---

# BoardGuard 受控改版工作流

使用本技能时，必须通过 BoardGuard 共用命令行工具（`python -B -X utf8 -m boardguard`）推进全部步骤，让查询、计划、冻结契约、白名单执行和独立验收自动留存完整审计证据。

## 适用范围与边界

- **当前支持**：Windows 本机嘉立创EDA专业版、本地单板单页 `.eprj3` 工程、单个原理图器件实例的 `Description`（说明）字段修改（白名单操作 `update_schematic_description`）。
- **必须先停下说明或追问**：
  - 需求含糊、缺少可核验目标值（例如“让呼吸慢一点”“优化一下电路”）时，先向用户追问明确目标。
  - 请求修改非 `Description` 字段（如换料、改阻值/料号/封装、删件、连线、PCB 布局）或涉及多页/多板工程时，明确说明当前首版仅支持单页原理图实例 `Description` 字段受控改版，不越权操作。

## 强制禁令

1. **禁止**直接用文本工具、Python 或自定义脚本修改 `.eprj3`、`.esch2`、`.epcb2` 等工程文件。
2. **禁止**将模型自己生成的 JavaScript/Python 代码或命令传给嘉立创EDA CLI 作为编辑脚本执行；写入只能通过 `execute-and-verify` 调用内置白名单固定操作。
3. **禁止**跳过两步只读查询，或凭猜测编造器件 ID、属性 ID 和当前值。
4. **禁止**在用户明确确认结构化计划之前执行 `confirm-plan` 或 `execute-and-verify`。
5. **禁止**绕过独立验收器自判成功；仅当 `06_verification/验收报告.json` 返回 `PASS` 且 `original_preserved` 为 `true` 时，才可报告验收通过。

## 标准执行步骤

在 BoardGuard 仓库根目录运行以下命令（若当前会话工作目录不在仓库根目录，先在 PowerShell 中设置 `$env:PYTHONPATH = "<BoardGuard仓库路径>"`）：

### 1. 初始化任务

记录原工程路径、用户原始自然语言要求、当前真实模型标识和原件文件指纹（任务证据自动写入原工程目录之外）：

```powershell
python -B -X utf8 -m boardguard init-task --project "<工程目录>" --task "<用户原始任务文本>" --model "<当前真实模型标识>"
```

从返回 JSON 读取 `task_dir`，后续所有步骤均传入该 `--task-dir`。

### 2. 只读查询 1：按位号查找器件

```powershell
python -B -X utf8 -m boardguard find-component --task-dir "<task_dir>" --designator "<位号>"
```

- 读取返回的 `result.component_id`、`result.sheet_uuid`、`result.available_fields`。
- 若返回 `ok: false`（如 `DESIGNATOR_NOT_FOUND`、`AMBIGUOUS_DESIGNATOR`、`UNSUPPORTED_PROJECT`），**立即停止**，把具体错误码、原因及候选建议如实报告给用户。

### 3. 只读查询 2：按器件 ID 查询属性与当前值

必须使用步骤 2 返回的 `component_id` 发起第二次查询（默认通过临时副本调用嘉立创EDA 核对原生网表）：

```powershell
python -B -X utf8 -m boardguard get-attribute --task-dir "<task_dir>" --component-id "<component_id>" --field Description
```

- 读取返回的 `result.current_value`、`result.attribute_id`、`result.value_source` 和 `result.writable_by_whitelist`。
- 若返回 `FIELD_MISSING`、`AMBIGUOUS_FIELD` 或当前值为空，**立即停止**并向用户说明缺失字段与该器件现有字段列表。

### 4. 生成结构化修改计划并等待用户确认

根据步骤 3 返回的 `current_value` 与用户任务计算目标新值，生成待确认计划：

```powershell
python -B -X utf8 -m boardguard create-plan --task-dir "<task_dir>" --new-value "<目标新值>"
```

将返回的 `plan` 清楚展示给用户，至少包含：
- 目标位号、器件 ID、所在原理图页与字段（`Description`）
- 改前当前值（来自步骤 3 工具返回）与拟改新值
- 允许修改范围与受保护范围
- 计划指纹 `plan_sha256`

**在此暂停并等待用户明确回复确认。** 若用户要求调整目标值，重新执行 `create-plan` 并再次请用户确认；若用户取消，结束任务。

### 5. 冻结验收规则

收到用户明确确认后，传入用户确认对应的 `plan_sha256` 冻结独立验收契约（程序会自动核对原工程尚未变化）：

```powershell
python -B -X utf8 -m boardguard confirm-plan --task-dir "<task_dir>" --confirmed-by user --plan-sha256 "<plan_sha256>" --note "<用户确认意见摘要>"
```

### 6. 白名单执行与独立验收

程序会再次核对原工程与冻结计划一致，在独立副本调用固定白名单脚本修改并保存，关闭写入会话后调用 `核心工具/独立验收.py` 重开候选工程并出具独立判定：

```powershell
python -B -X utf8 -m boardguard execute-and-verify --task-dir "<task_dir>"
```

## 汇报与证据交付

完成后向用户简洁汇报：
1. 总体结论（`PASS` / `FAIL` / `UNKNOWN`）与独立验收退出码。
2. 目标字段改前值、目标值与重开读回实际值；若原生保存调整了 `zIndex`，列出 `target_save_metadata`。
3. 越权变更、受保护文件变化、新增原理图规则问题，以及 `original_preserved` 原件保护结果。
4. 合格候选工程路径（仅 `PASS` 时可交付）及审计证据路径：`<task_dir>/07_audit_summary.json` 与 `<task_dir>/06_verification/验收报告.json`。
