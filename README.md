# BoardGuard

**BoardGuard · 嘉立创 EDA 智能硬件工程助手与自动验收工作台**

面向嘉立创 EDA 已有工程，围绕读懂电路、受控改版、独立审查和编辑器协作四个场景开发。用户可以让 AI 规划改版，也可以交给 BoardGuard 审查人工或其他 Agent 生成的工程。用户确认后，BoardGuard 在副本上执行允许的操作，重开工程独立核对目标和越权变化。

当前 Windows 桌面版支持单板单页 `.eprj3` 工程的器件说明改版与已有改版审查。产品后续按实际验收逐步扩展到选中器件问答、报告定位、换料、局部原理图调整、PCB 同步和指定网络布线。 [Windows 安装说明](packaging/windows/README.md)

参赛话题 `#嘉立创EDA AI生态热身赛`

- [项目计划书](项目文档/BoardGuard%20项目计划书.md)
- [阶段路线](项目文档/赛道决策与迭代路线.md)
- [技术调研报告](项目文档/技术调研报告.md)

## 前置条件

- **系统**：Windows
- **源码运行与构建**：Python 3（实测 `3.13`）
- **嘉立创EDA专业版与 CLI**：本机已安装嘉立创EDA专业版（已实测 `4.1.126`），内置 CLI `lceda-pro` 可在 `PATH` 中调用，或通过 `--cli` 指定 `lceda-pro.exe` 路径
- **样例来源**：可访问 GitHub 自动下载官方公开样例，或手动下载固定提交样例后通过 `--sample-dir` 指定本地目录

## A 阶段：受控改版工具与 Codex Skill

当前受控写入支持本地单板单页 `.eprj3` 工程的原理图器件实例说明字段 `Description`（白名单操作 `update_schematic_description`）。工具包 `boardguard/` 供 Codex Skill 和 Windows 桌面版共用。

**T7-A 已通过。** 新 Codex 会话使用 `gpt-6.2-sol`，在用户确认后为公开电子徽章工程的 C1 说明追加备注。嘉立创保存副本，重开后独立验收通过。[T7-A 实测记录](项目文档/技术调研报告.md#t7-a-实测记录)

### Skill 安装与运行（Codex）

1. 将仓库中的 [skills/boardguard](skills/boardguard/SKILL.md) 复制到 Codex 技能目录：

   ```powershell
   Copy-Item -Recurse -Force 'skills/boardguard' "$env:USERPROFILE\.codex\skills\boardguard"
   ```

2. 新开一个全新的 Codex 会话，只向模型提供目标工程路径和自然语言改版要求（若会话不在本仓库根目录，设置 `$env:PYTHONPATH = "<BoardGuard仓库路径>"` 即可调用 `-m boardguard`）。
3. 模型按 Skill 协议顺序执行两步只读查询、输出结构化计划并等待用户确认；确认后自动冻结验收规则、在独立副本调用嘉立创EDA 修改保存，并由独立验收器重开复验，完整证据保存在 `阶段零技术验证/运行归档/A阶段任务-<时间戳>/07_audit_summary.json`。

### 共用命令行步骤

```powershell
# 1. 初始化任务并锁存原件指纹
python -B -X utf8 -m boardguard init-task --project "<工程目录>" --task "<用户原始要求>" --model "<模型标识>"

# 2. 只读查询 1：按位号查找器件（返回 component_id）
python -B -X utf8 -m boardguard find-component --task-dir "<task_dir>" --designator "<位号>"

# 3. 只读查询 2：按 component_id 查询 Description 与当前值
python -B -X utf8 -m boardguard get-attribute --task-dir "<task_dir>" --component-id "<component_id>" --field Description

# 4. 生成待确认计划（输出 plan_sha256）
python -B -X utf8 -m boardguard create-plan --task-dir "<task_dir>" --new-value "<目标说明文本>"

# 5. 用户确认后冻结验收契约
python -B -X utf8 -m boardguard confirm-plan --task-dir "<task_dir>" --confirmed-by user --plan-sha256 "<plan_sha256>"

# 6. 执行白名单修改并独立重开验收
python -B -X utf8 -m boardguard execute-and-verify --task-dir "<task_dir>"
```

### 单元测试与真实编辑器集成测试

```powershell
# A 阶段离线单元测试（查询异常、未确认拦截、基线变化拦截、白名单门禁）
python -B -X utf8 -m unittest tests/test_phase_a_unit.py -v

# B 阶段第一步离线测试（假模型多轮工具编排、负例拦截与桌面窗口状态）
python -B -X utf8 -m unittest tests/test_phase_b_plan.py -v

# B 阶段第二步离线测试（桌面确认执行、防重、失败展示与候选替换拦截）
python -B -X utf8 -m unittest tests/test_phase_b2_desktop.py -v

# 真实嘉立创EDA 端到端集成测试（在公开电子徽章样例的独立副本上修改非 U2 器件）
python -B -X utf8 tests/test_phase_a_integration.py

# B2 模拟模型 + 真实嘉立创EDA 桌面联调与候选替换拦截测试
python -B -X utf8 tests/test_phase_b2_integration.py
```

## B 阶段：Windows 桌面受控改版与验收窗口

桌面单窗口基于 Python `Tkinter/ttk`，通过 DeepSeek（`deepseek-flash`，非流式，关闭思考模式）驱动两步只读查询并生成待确认计划；用户点击「确认执行」后，由本地白名单调用嘉立创EDA修改独立副本、保存并独立重开验收，通过后复核候选指纹再打开候选工程。

**T7-B 已通过。** 在一个新建的 Windows 桌面任务中，`deepseek-flash` 动态查询公开电子徽章工程的 R3 并生成说明修改计划。用户确认后，嘉立创EDA 保存工程副本，独立验收重开核对通过，原件 5 个文件指纹一致。通过验收的副本已在嘉立创EDA 窗口打开。[T7-B 实测记录](项目文档/技术调研报告.md#t7-b-实测记录)

```powershell
python -B -X utf8 -m boardguard.desktop
```

- **模型凭证**：填写 DeepSeek API Key 后可先点「测试连接」。点「保存设置」将密钥保存到当前 Windows 用户的凭据管理器，下次启动自动使用。也可以用环境变量 `DEEPSEEK_API_KEY`，优先级为窗口输入、已保存密钥、环境变量。
- **操作流程**：选择本地 `.eprj3` 工程，输入改版要求并点击「生成计划」。默认「追加说明」，BoardGuard 保留原文并高亮新增内容。核对目标和范围后点击「确认执行」。需要整段改写时，选择「替换整条说明」。[真实模型追加实测](项目文档/技术调研报告.md#追加说明原文保护实测)
- **交付与报告**：仅当整体与独立验收均为 `PASS`、退出码为 `0`、原件指纹一致且候选与报告匹配时，启用「打开候选工程」；点击打开前再次校验候选目录文件指纹，通过后调用 `lceda-pro open --path <eprj3> --headless false` 打开，并可通过「查看验收报告」「打开证据目录」查阅证据。
- **证据位置**：每次运行在 `阶段零技术验证/运行归档/B阶段计划-<时间戳>/` 下保存查询记录、`03_plan.json`、`03_model_exchange.json`、`04_confirmation.json`、`04_contract.json`、`06_verification/验收报告.json` 和 `07_audit_summary.json`。

## 公开样例复跑

该入口验证的是**验收工具和嘉立创EDA 原生保存兼容性**（无需模型账号，不依赖本地历史实验归档）。输入固定为 [嘉立创公开电子徽章样例](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai/tree/84560a02a06ae3804fc7fb548f816f890463e947/board/rev3-4layer)（提交 `84560a02a06ae3804fc7fb548f816f890463e947`），文件清单与 SHA-256 见 [公开电子徽章样例.json](核心工具/样例清单/公开电子徽章样例.json)，验收规则见 [U2说明字段验收规则.json](核心工具/规则样例/U2说明字段验收规则.json)。

```powershell
python -B -X utf8 '核心工具/复跑公开样例.py'
```

常用参数：

```powershell
# 手动指定嘉立创EDA CLI 路径
python -B -X utf8 '核心工具/复跑公开样例.py' --cli 'D:/EDA/lceda-pro.exe'

# 使用已下载的同版本本地样例目录（仍会逐文件校验 SHA-256）
python -B -X utf8 '核心工具/复跑公开样例.py' --sample-dir 'D:/path/to/rev3-4layer'
```

### 五案预期

脚本以同一份 `U2.Description` 验收规则逐案核验，并附带两项小型回归检查（合并告警新增对象识别、样例校验不匹配拦截）。全部预期达成时返回退出码 `0`。

| 用例 | 构造方式 | 预期 | 关键证据 |
|---|---|---|---|
| `01_脚本构造合规` | 脚本构造 | `PASS` | 仅 `U2.Description` 达到目标值，无越权与新增告警 |
| `02_嘉立创原生保存合规` | 嘉立创EDA 修改保存 | `PASS` | 保存并重开后目标达成、无越权与新增告警；若保存调整了 `zIndex`，记录于 `target_save_metadata` |
| `03_目标达成但额外删除C1` | 脚本构造 | `FAIL` | `unapproved_native_changes.removed` 准确列出 `C1` |
| `04_候选仍为基线` | 未修改基线 | `FAIL` | 列出实际值与目标值，`findings` 包含「目标未达成」 |
| `05_合规但受保护PCB变化` | 脚本故障注入 | `FAIL` | 向 `.epcb2` 末尾追加换行，`changed_protected_files` 列出 `pcb/PCB1.epcb2` |

### 报告位置

每次运行会在 `阶段零技术验证/运行归档/公开样例验收-<时间戳>/` 下创建新目录（该目录已被 `.gitignore` 忽略，不进入 Git）：

- 汇总报告：`公开样例验收汇总.json`
- 各案独立报告：`<用例目录>/验收报告.json`
- 原生写入日志：`02_嘉立创原生写入证据/`

### 常见失败处理

- **下载失败**：检查能否访问 `raw.githubusercontent.com`；无法直连时，从上述官方固定提交手动下载清单中的 5 个文件，保持相对目录结构后用 `--sample-dir` 运行。
- **校验失败**：程序会在调用嘉立创EDA 之前直接停止并报出不匹配的文件与 SHA-256。请确认文件来自固定提交 `84560a02a06ae3804fc7fb548f816f890463e947`，且未被编辑器修改或自动转换换行符。
- **客户端连接失败**：先运行 `lceda-pro doctor` 检查本机嘉立创EDA专业版桥接与版本状态；若命令不在 `PATH` 中，使用 `--cli` 指定 `lceda-pro.exe` 完整路径。

## 其他命令与归档说明

查看单次独立验收命令参数：

```powershell
python -B -X utf8 '核心工具/独立验收.py' --help
```

复跑本地 555 历史实验样例（需保留原电脑 Phase 0 运行归档）：

```powershell
python -B -X utf8 '核心工具/复跑验收样例.py'
```

`项目文档/` 中历史实验报告指向 `阶段零技术验证/运行归档/`、`参考证据/`、`固定样本/` 等原始记录的链接依赖本地归档，未包含在 Git 仓库中。
