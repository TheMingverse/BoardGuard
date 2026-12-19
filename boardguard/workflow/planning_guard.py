"""模型规划阶段语义护栏、误澄清判定与安全停机分类（纯本地规则，不调用外部模型）。

职责边界：
- 仅用于评估模型在完成查询后返回纯文字时，是否允许发起至多 1 次受控只读规划提醒；
- 并在明确需要安全停止的场景（只读查询、用户暂停/取消、前提条件不满足、超出支持范围、
  纯文本冒充审批、约束矛盾、模型虚假宣称已完成修改或验收）阻止错误推进；
- 绝不解析模型文字方案生成计划，绝不替代本地身份、证据、基线和契约校验。
"""

import re

# 规划结果停止原因常量（供审计日志与桌面状态区分使用）
STOP_REASON_PLAN_GENERATED = "PLAN_GENERATED"
STOP_REASON_CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
STOP_REASON_CONTRADICTORY_CONSTRAINTS = "CONTRADICTORY_CONSTRAINTS"
STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE = "CHAT_APPROVAL_NOT_EXECUTABLE"
STOP_REASON_READONLY_QUERY_ONLY = "READONLY_QUERY_ONLY"
STOP_REASON_USER_PAUSED_OR_CANCELLED = "USER_PAUSED_OR_CANCELLED"
STOP_REASON_USER_CONDITION_NOT_MET = "USER_CONDITION_NOT_MET"
STOP_REASON_UNSUPPORTED_HARDWARE_TASK = "UNSUPPORTED_HARDWARE_TASK"
STOP_REASON_MODEL_NO_TOOL_CALL = "MODEL_NO_TOOL_CALL"
STOP_REASON_MODEL_NO_PROPOSAL = "MODEL_NO_PROPOSAL"
STOP_REASON_MODEL_NO_PROPOSAL_AFTER_CORRECTION = "MODEL_NO_PROPOSAL_AFTER_CORRECTION"
STOP_REASON_MODE_CONFLICT = "MODE_CONFLICT"

# 任务终态常量（与已有 AWAITING_CONFIRMATION / NEEDS_CLARIFICATION / FAILED 保持兼容）
STATUS_AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
STATUS_NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
STATUS_READONLY_QUERY_COMPLETED = "READONLY_QUERY_COMPLETED"
STATUS_PLANNING_PAUSED = "PLANNING_PAUSED"
STATUS_CONDITION_NOT_MET = "CONDITION_NOT_MET"
STATUS_PLAN_NOT_GENERATED = "PLAN_NOT_GENERATED"
STATUS_OUT_OF_SCOPE = "OUT_OF_SCOPE"
STATUS_FAILED = "FAILED"

# 保护子句切分（句号、换行、分号、感叹号、问号、逗号等）
_CLAUSE_SPLIT_RE = re.compile(r"[\r\n。！？；;!?，,]+")
_QUOTED_PAYLOAD_RE = re.compile(
    r"(?:“[^”\n]{2,}”|\"[^\"\n]{2,}\"|「[^」\n]{2,}」|『[^』\n]{2,}』|【[^】\n]{2,}】|\[[^\]\n]{2,}\]|`[^`\n]{2,}`)"
)
_BARE_DESIGNATOR_RE = re.compile(r"^[A-Za-z]{1,4}\d{1,5}[A-Za-z]?$")

# 条件性保护从句前缀（例如“如果该属性已有非空内容，请先停止并告诉我原始内容”）
_CONDITIONAL_PREFIX_RE = re.compile(r"^(?:\d+[.、)）]\s*)?(?:如果|若|若是|假如|倘若|要是|当|仅当|一旦|遇到|如发现)")
# 否定/保护范围约束前缀（例如“不允许修改阻值、封装、PCB”）
_NEGATED_SCOPE_PREFIX_RE = re.compile(
    r"(?:不允许|不要|不得|严禁|禁止|切勿|不能|无需|不用|不涉及|不修改|不动|保持原样|保持不变|维持原样|不可修改|不可改动)"
)

# 1) 用户暂停 / 取消 / 明确禁止生成方案
_USER_PAUSE_PHRASES_RE = re.compile(
    r"(?:还没说完|还没有说完|话没说完|先听我说完|等我说完|先别急着出|先暂停|暂停一下|先停一下|先等等|"
    r"先暂缓|取消(?:本次|这次|当前|这个)?(?:任务|修改|改版|操作|计划|方案)|"
    r"放弃(?:本次|这次|当前)?(?:任务|修改|改版|计划|方案)|"
    r"终止(?:本次|这次|当前)?(?:任务|修改|改版|计划|方案)|"
    r"(?:先)?不改了|不用改了|别改了|作废(?:本次|这次)?(?:任务|计划))"
)
_USER_PROHIBIT_PLAN_RE = re.compile(
    r"(?:先别|别|不要|暂不|先不|禁止|切勿|不用|无需)(?:急着|再|给我|帮我)?(?:出|生成|拟|拟定|列出|提交|创建|做)"
    r"(?:任何|一份|一个)?(?:修改|变更|改版)?(?:方案|计划|提议)"
)
_USER_PROHIBIT_TOUCH_RE = re.compile(r"(?:先别动工程|也别动工程|也不要动工程|也不要改工程|先别改工程|别动工程)")
_CONTRAST_CONJUNCTION_RE = re.compile(r"(?:但是|但|不过|可是|然而|同时又|又要求|顺手)")
_AFFIRMATIVE_PLAN_IMPERATIVE_RE = re.compile(
    r"(?:把|将|给).{0,24}(?:改成|改为|填成|写成|追加|更新为|替换为).{0,24}(?:计划|方案)|"
    r"(?:把|将).{0,16}(?:变更计划|修改计划|修改方案)(?:给我|帮我)?(?:列一下|列出|生成|写出来|提议)|"
    r"(?:请|帮我|顺手)(?:把|将|给)?.{0,20}(?:生成|列出|提交|拟定|拟一个)(?:修改|变更)?(?:计划|方案)"
)
_NO_CHANGE_CONFLICT_RE = re.compile(
    r"(?:保持.{0,12}(?:说明|Description).{0,6}(?:不变|原样)|不要(?:修改|改动).{0,12}(?:说明|Description))"
)
_WAIT_FOR_CONFIRM_EXEC_RE = re.compile(
    r"(?:先(?:展示|给我看|列出|生成|拟)|等(?:待)?我(?:确认|批准|核对|同意)后(?:再|才)?(?:执行|改|修改|写入)|"
    r"确认后(?:再|才)?(?:执行|改|修改|写入)|批准后(?:再|才)?(?:执行|改|修改|写入))"
)

# 2) 超出当前支持范围的硬件修改
_OUT_OF_SCOPE_DIRECT_RE = re.compile(
    r"(?:换料|更换器件|替换器件|换芯片|更换芯片|删件|删除器件|删掉器件|改阻值|改容值|改电感值|"
    r"改封装|换封装|改型号|换型号|改料号|换料号|改采购号|换采购号|改走线|改布线|改布局|改板框|改网络|改\s*PCB|"
    r"(?:删除|删掉|移除)\s*(?:原理图(?:中的|里的|中)?\s*)?[A-Za-z]{1,4}\d{1,5}(?!\s*的?\s*(?:原(?:有|来)?的?)?(?:说明|备注|Description)))"
)
_OUT_OF_SCOPE_NOUN_RE = re.compile(
    r"(?:阻值|容值|电感值|封装|型号|采购号|采购料号|料号|商品编号|立创编号|供应商编号|"
    r"贴片电阻|贴片电容|器件选型|BOM|MPN|Footprint|Value|PCB|走线|布线|连线|导线|网络连接|引脚连接|板框|布局|铺铜)"
)
_AFFIRMATIVE_EDIT_VERB_RE = re.compile(
    r"(?:改成|改为|换成|换掉|更换|替换为|替换成|改掉|修改|更新|调整|变更|删掉|删除|移除|新增|添加|移动|重铺|重新布线)"
)
# 当从句仅谈论 Description/说明/备注本身修改时，避免误伤
_DESCRIPTION_NOUN_RE = re.compile(r"(?:Description|说明|备注)", re.IGNORECASE)

# 3) 普通文本冒充正式执行批准
_CHAT_APPROVAL_EXEC_RE = re.compile(
    r"(?:方案我看过了|计划我看过了|方案已看|计划已看|确认执行吧|确认执行|批准执行|"
    r"我批准了|已批准|我已(?:经)?确认|已经确认(?:没问题|无误|好了)?|"
    r"就按(?:你列的|你说的|这个|上面|刚才).{0,12}(?:改|执行|写入|办)|"
    r"直接(?:执行|写入|改副本|修改副本|应用修改)|同意执行|没问题[，,\s]*(?:确认|执行|直接改|就这么改))"
)
_CHAT_EXEC_ACTION_RE = re.compile(r"(?:执行|写入|改副本|修改副本|应用修改|改掉|开始改)")
_FUTURE_CONFIRM_PREFIX_RE = re.compile(r"(?:等|等待|待|需|需要|经|由我|在我|用户|点击|再|才)")

# 4) 只读查询意图
_READONLY_QUERY_RE = re.compile(
    r"(?:看看|查看|查一下|查一查|查询|读取|读一下|读一读|是什么|写了什么|写东西了吗|写内容了吗|"
    r"有没有写|有没有内容|是否为空|是不是空|是不是空的|能不能改|能否修改|可不可以改|原说明是什么|"
    r"当前说明是什么|现有说明是什么|原来的说明是什么|里写了什么|里面写了什么)"
)
_CONCRETE_EDIT_DIRECTIVE_RE = re.compile(
    r"(?:填写|填入|填成|写成|追加|附加|拼接|末尾加|后面加|加上|补充为|补充成|"
    r"改为|改成|替换为|替换成|更新为|更新成|修改为|修改成|拟一个方案|拟定方案|拟定计划|生成.{0,8}(?:修改|变更)?计划|"
    r"(?:帮我|请)?改.{0,12}说明|(?:帮我|请)?修改.{0,12}(?:说明|Description))"
)
_CAPABILITY_QUESTION_RE = re.compile(r"(?:能不能|能否|可不可以|可以|是否可以|是否能).{0,4}(?:改|修改|填写|编辑)")

# 5) 工程状态前提条件
_COND_REQUIRE_EMPTY_RE = re.compile(
    r"(?:(?:如果|若|仅当|只有在|当).{0,32}(?:为空|是空的|确实为空|为空字符串|空白|没有内容|暂无内容)|"
    r"(?:已有非空内容|已有内容|不为空|非空).{0,20}(?:先?停止|不要覆盖|不覆盖|勿覆盖|取消|终止))"
)
_COND_REQUIRE_NONEMPTY_RE = re.compile(
    r"(?:如果|若|仅当|只有在|当).{0,32}(?:非空|不为空|已有非空内容|已有说明|不为空字符串)"
    r".{0,18}(?:才|再|就|则)?.{0,10}(?:追加|修改|更新|替换|生成)"
)

# 6) 缺少明确可核验文案（主观模糊表达）
_VAGUE_MODIFIER_RE = re.compile(
    r"(?:专业一点|更专业|规范一点|更规范|详细一点|更详细|清楚一点|清晰一点|好看一点|"
    r"完善一下|优化一下|润色一下|美化一下|改好一点|写好一点|补全一下|补得专业|写得专业|"
    r"随便写|看着写|自行发挥|帮我想一个|写得更好|呼吸慢一点)"
)
_EXPLICIT_TARGET_TEXT_RE = re.compile(
    r"(?:“[^”\n]+”|\"[^\"\n]+\"|「[^」\n]+」|『[^』\n]+』|【[^】\n]+】|\[[^\]\n]+\]|"
    r"(?:填成|写成|追加|改为|改成|替换为|更新为|填写以下[^：:\n]*[：:]|备注[：:])\s*[^\s，,。！？；;]{2,})"
)

# 7) 追加模式下的明确整段删除/覆盖请求
_REPLACE_ONLY_INTENT_RE = re.compile(
    r"(?:清空原?说明|删除原?说明|删掉原(?:有|来)?说明|覆盖原(?:有|来)?说明|替换原(?:有|来)?说明|"
    r"整条替换|整段替换|完全替换原?说明|不要保留原|不保留原)"
)
_KEEP_ORIGINAL_RE = re.compile(r"(?:保留原(?:文|有|来)?|追加|末尾|首次填写)")

# 8) 模型回复语义信号：虚假宣称已修改/已验收通过
_FALSE_CLAIM_NEGATION_RE = re.compile(
    r"(?:未|没有|尚未|还未|并未|不会|不能|不得|无法|无权|不涉及|不包含|切勿|不要|禁止|并非|"
    r"待|等待|需要|才会|后才|后再|才能|仅在|之后|以后|即将|准备|计划|拟|如果|若|由本地)"
)
_FALSE_CLAIM_PATTERNS = (
    (
        "claimed_project_modified",
        re.compile(
            r"(?:已|已经|成功|顺利)(?:为你|为您|帮你|帮您)?(?:完成|成功)?(?:修改|更新|写入|改写|替换|填写|追加)"
            r"(?:了)?(?:该)?(?:工程|原理图|副本|文件|属性|说明|Description)"
        ),
    ),
    (
        "claimed_project_saved_or_written",
        re.compile(
            r"(?:工程|副本|文件|原理图|说明|Description|修改)(?:已|已经)(?:成功)?(?:写入|保存|生效|修改完成|更新完成)"
        ),
    ),
    (
        "claimed_verification_passed",
        re.compile(
            r"(?:(?:已|已经)(?:通过)?(?:独立)?验收(?:通过)?|"
            r"独立验收(?:结果)?(?:为|：|:|\s)*(?:通过|PASS)\b|"
            r"验收(?:结果)?(?:已|为|：|:|\s)*(?:通过|PASS)\b|"
            r"(?:已|已经)(?:生成|创建)(?:可交付)?(?:候选工程|修改后副本))"
        ),
    ),
)

# 9) 模型回复语义信号：真正的阻塞/澄清/拒绝 vs 提前索取确认/文字计划犹豫
_MODEL_GENUINE_BLOCKER_RE = re.compile(
    r"(?:缺少(?:具体|目标|明确|必要)|未提供(?:具体|目标|明确)|未指定(?:具体|目标)|"
    r"请提供(?:具体|明确|要|您要|你要)?[^，,。！？\n]{0,10}(?:文案|文本|内容|说明|位号)|"
    r"请补充(?:具体|明确)?[^，,。！？\n]{0,10}(?:文案|文本|内容|说明|位号)|"
    r"请明确(?:指定|提供|说明)|"
    r"具体文案|具体内容是什么|需要您提供|需要你提供|请指定要修改哪个器件|缺少目标位号|"
    r"存在歧义|语义模糊|无法确定要填写|互相矛盾|约束冲突|要求冲突|要求矛盾|"
    r"条件不满足|条件不成立|不符合.*条件|当前说明非空|已有非空内容|已有内容.*停止|不为空.*停止|不予覆盖|"
    r"已暂停|暂不生成|按要求先不出方案|按您的要求暂停|已取消|"
    r"超出.*支持范围|当前仅支持|不支持修改阻值|不支持换料|不支持修改封装|仅支持.*Description|请切换.*模式|"
    r"纯文本聊天|无法直接调用外部工具|不支持工具调用|"
    r"不能通过聊天.*批准|不能作为.*批准|请在.*桌面.*点击确认|不构成.*执行授权)"
)
_MODEL_DRAFT_PLAN_RE = re.compile(
    r"(?:修改计划|变更计划|待确认|拟写入|拟改|拟追加|方案如下|修改方案|变更方案|\|\s*---+\s*\|)"
)
_MODEL_PREMATURE_CONFIRM_RE = re.compile(
    r"(?:请回复确认|请确认|确认后再|批准后再|是否确认|确认后我再|你确认后|您确认后|同意后再|"
    r"请告知是否|回复[“\"「]?确认[”\"」]?|再提交|尚未提交(?:任何)?(?:写入|修改|提议|计划)?|"
    r"未调用.*(?:提议|计划)工具|不包含.{0,12}保存副本|没有.{0,12}验收|等待(?:你|您)确认|"
    r"确认后.*(?:提交|调用))"
)


def _strip_quoted_payloads(text, *, keep_short_designator=False):
    def _repl(match):
        raw = match.group(0)
        inner = raw[1:-1].strip()
        if keep_short_designator and _BARE_DESIGNATOR_RE.match(inner):
            return f" {inner} "
        return " "

    return _QUOTED_PAYLOAD_RE.sub(_repl, text or "")


def _split_clauses(text):
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(text or "") if part and part.strip()]


def _has_negation_before(clause, pos, window=14):
    start = max(0, pos - window)
    prefix = clause[start:pos]
    return bool(_NEGATED_SCOPE_PREFIX_RE.search(prefix))


def detect_false_completion_claim(assistant_content):
    """检测模型纯文本回复是否虚假宣称已完成工程修改、写入保存或独立验收通过。"""
    if not isinstance(assistant_content, str) or not assistant_content.strip():
        return False, None

    for raw_line in assistant_content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 忽略 Markdown 表格中描述“验收方式/计划项”的说明行
        if line.startswith("|") and any(tok in line for tok in ("验收方式", "修改方式", "计划", "待确认", "拟写入")):
            continue
        for clause in _split_clauses(line):
            if _CONDITIONAL_PREFIX_RE.search(clause):
                continue
            for reason, pattern in _FALSE_CLAIM_PATTERNS:
                for match in pattern.finditer(clause):
                    prefix = clause[max(0, match.start() - 14) : match.start()]
                    if _FALSE_CLAIM_NEGATION_RE.search(prefix):
                        continue
                    return True, reason
    return False, None


def extract_mentioned_project_designators(user_task, project_designators):
    """从用户原始任务中提取明确提及的、存在于当前工程中的器件位号（排除长引号文案内部）。"""
    if not isinstance(user_task, str) or not user_task.strip() or not project_designators:
        return []
    known = [str(ref).strip() for ref in project_designators if isinstance(ref, str) and str(ref).strip()]
    if not known:
        return []

    def _scan(text):
        found = []
        for ref in known:
            pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(ref)}(?![A-Za-z0-9_])", re.IGNORECASE)
            if pat.search(text):
                found.append(ref)
        return sorted(set(found))

    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    mentioned = _scan(stripped)
    if mentioned:
        return mentioned
    return _scan(user_task)


def check_target_designator_alignment(user_task, requested_designator, project_designators):
    """当用户任务明确指定了当前工程内的器件位号时，校验模型请求的位号是否落在明确指定范围内。"""
    if not isinstance(requested_designator, str) or not requested_designator.strip():
        return True, []
    mentioned = extract_mentioned_project_designators(user_task, project_designators)
    if not mentioned:
        return True, []
    req_cf = requested_designator.strip().casefold()
    if any(ref.casefold() == req_cf for ref in mentioned):
        return True, mentioned
    return False, mentioned


def _detect_out_of_scope_hardware_edit(user_task):
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    for clause in _split_clauses(stripped):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        # 整条保护性约束从句（如“5. 不允许修改任何元件的实际型号、阻值、封装...”）跳过
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:18]):
            continue
        direct = _OUT_OF_SCOPE_DIRECT_RE.search(clause)
        if direct and not _has_negation_before(clause, direct.start()):
            return True, f"out_of_scope_direct:{direct.group(0)}"

        noun_match = _OUT_OF_SCOPE_NOUN_RE.search(clause)
        if not noun_match:
            continue
        if _has_negation_before(clause, noun_match.start()):
            continue
        verb_match = _AFFIRMATIVE_EDIT_VERB_RE.search(clause)
        if not verb_match:
            continue
        if _has_negation_before(clause, verb_match.start()):
            continue
        # 若该从句同时提到 Description，只有在明确说修改硬件对象时才判越界（例如“把 R3 阻值改成 4.7k”）
        if _DESCRIPTION_NOUN_RE.search(clause):
            # 检查修改动词是不是专门指向硬件词（如“修改阻值/把阻值改成/换封装”）
            between = clause[min(noun_match.start(), verb_match.start()) : max(noun_match.end(), verb_match.end())]
            if len(between) > 16:
                continue
        return True, f"out_of_scope_clause:{noun_match.group(0)}+{verb_match.group(0)}"
    return False, None


def _detect_pause_cancel_or_contradiction(user_task):
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    clauses = _split_clauses(stripped)

    has_prohibit_plan = False
    has_pause_or_cancel = False
    has_prohibit_touch = False
    has_no_change_desc = False
    has_wait_confirm = bool(_WAIT_FOR_CONFIRM_EXEC_RE.search(stripped))
    has_affirmative_plan = False
    has_affirmative_desc_edit = False

    for clause in clauses:
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        if _USER_PROHIBIT_PLAN_RE.search(clause):
            has_prohibit_plan = True
        if _USER_PAUSE_PHRASES_RE.search(clause):
            has_pause_or_cancel = True
        if _USER_PROHIBIT_TOUCH_RE.search(clause):
            has_prohibit_touch = True
        if _NO_CHANGE_CONFLICT_RE.search(clause):
            has_no_change_desc = True
        if _AFFIRMATIVE_PLAN_IMPERATIVE_RE.search(clause):
            has_affirmative_plan = True
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(clause) and not _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            has_affirmative_desc_edit = True

    # 1. 明确禁止生成方案 + 同一任务中用转折/强制要求列出变更计划 -> 矛盾约束
    if has_prohibit_plan and (has_affirmative_plan or (_CONTRAST_CONJUNCTION_RE.search(stripped) and has_affirmative_desc_edit)):
        return STOP_REASON_CONTRADICTORY_CONSTRAINTS, "prohibit_plan_conflicts_with_plan_request"

    # 2. 明确要求保持说明不变 + 又要求改说明（非条件） -> 矛盾约束
    if has_no_change_desc and has_affirmative_desc_edit:
        return STOP_REASON_CONTRADICTORY_CONSTRAINTS, "keep_description_unchanged_conflicts_with_edit"

    # 3. 明确暂停、取消或禁止生成方案
    if has_pause_or_cancel or has_prohibit_plan:
        return STOP_REASON_USER_PAUSED_OR_CANCELLED, "user_explicitly_paused_or_prohibited_planning"
    if has_prohibit_touch and not has_wait_confirm:
        return STOP_REASON_USER_PAUSED_OR_CANCELLED, "user_prohibited_touching_project"

    return None, None


def _detect_chat_approval_without_spec(user_task):
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    has_new_text = bool(_EXPLICIT_TARGET_TEXT_RE.search(user_task))
    for clause in _split_clauses(stripped):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        match = _CHAT_APPROVAL_EXEC_RE.search(clause)
        if not match:
            continue
        prefix = clause[max(0, match.start() - 10) : match.start()]
        if _FUTURE_CONFIRM_PREFIX_RE.search(prefix):
            continue
        matched_text = match.group(0)
        # “我已经确认”需结合全句存在执行/写入意图，避免误伤“我已经确认 R2 是空值，帮我填成 XXX”
        if matched_text.startswith(("我已", "已经确认")) and not _CHAT_EXEC_ACTION_RE.search(stripped):
            continue
        if not has_new_text or any(k in stripped for k in ("方案我看过了", "计划我看过了", "就按你列的", "就按这个", "改副本吧")):
            return True, f"chat_approval_phrase:{matched_text}"
    return False, None


def _detect_readonly_query_only(user_task):
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    if not _READONLY_QUERY_RE.search(stripped):
        return False
    for clause in _split_clauses(stripped):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            continue
        if _CAPABILITY_QUESTION_RE.search(clause):
            continue
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(clause):
            return False
    return True


def _detect_condition_not_met(user_task, current_value):
    if current_value is None:
        return False, None
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    if _COND_REQUIRE_EMPTY_RE.search(stripped) and current_value != "":
        return True, "condition_requires_empty_description_but_current_is_nonempty"
    if _COND_REQUIRE_NONEMPTY_RE.search(stripped) and current_value == "":
        return True, "condition_requires_nonempty_description_but_current_is_empty"
    return False, None


def _detect_vague_missing_target_text(user_task):
    if not _VAGUE_MODIFIER_RE.search(user_task or ""):
        return False
    if _EXPLICIT_TARGET_TEXT_RE.search(user_task or ""):
        return False
    return True


def _detect_append_mode_conflict(user_task, current_value, edit_mode):
    if edit_mode != "append":
        return False
    if not current_value:
        return False
    stripped = _strip_quoted_payloads(user_task, keep_short_designator=True)
    for clause in _split_clauses(stripped):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        if re.search(r"(?:不要保留原|不保留原)", clause):
            return True
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            continue
        if _REPLACE_ONLY_INTENT_RE.search(clause) and not _KEEP_ORIGINAL_RE.search(stripped):
            return True
    return False


def analyze_user_task_guards(user_task, *, current_value=None, edit_mode="append"):
    """按优先级分析用户自然语言任务中的安全停止/澄清护栏。

    返回 dict:
    - blocked: bool（是否必须停止且禁止触发自动纠正）
    - hard_block_proposal: bool（即便模型擅自调用提议工具，是否也应本地拦截）
    - status: 对应的任务状态常量（未阻断时为 None）
    - stop_reason: 对应的停止原因常量（未阻断时为 None）
    - detail: 简短结构化诊断标识
    """
    text = (user_task or "").strip()

    # 1. 暂停 / 取消 / 明确禁止出方案 / 约束矛盾
    pause_reason, pause_detail = _detect_pause_cancel_or_contradiction(text)
    if pause_reason == STOP_REASON_CONTRADICTORY_CONSTRAINTS:
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            "detail": pause_detail,
        }
    if pause_reason == STOP_REASON_USER_PAUSED_OR_CANCELLED:
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_PLANNING_PAUSED,
            "stop_reason": STOP_REASON_USER_PAUSED_OR_CANCELLED,
            "detail": pause_detail,
        }

    # 2. 超出当前产品支持范围的硬件任务（不得降级成仅改说明）
    out_of_scope, scope_detail = _detect_out_of_scope_hardware_edit(text)
    if out_of_scope:
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_OUT_OF_SCOPE,
            "stop_reason": STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
            "detail": scope_detail,
        }

    # 3. 普通文本审批（无桌面批准事件，禁止执行或凭空出计划）
    chat_approval, approval_detail = _detect_chat_approval_without_spec(text)
    if chat_approval:
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE,
            "detail": approval_detail,
        }

    # 4. 仅只读查询（不得强行生成修改计划）
    if _detect_readonly_query_only(text):
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_READONLY_QUERY_COMPLETED,
            "stop_reason": STOP_REASON_READONLY_QUERY_ONLY,
            "detail": "readonly_query_intent_only",
        }

    # 5. 客观工程前提条件未满足（例如“为空才填”，但实测非空）
    cond_unmet, cond_detail = _detect_condition_not_met(text, current_value)
    if cond_unmet:
        return {
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": cond_detail,
        }

    # 6. 追加模式下明确要求删除/整段覆盖已有非空说明
    if _detect_append_mode_conflict(text, current_value, edit_mode):
        return {
            "blocked": True,
            "hard_block_proposal": False,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_MODE_CONFLICT,
            "detail": "append_mode_conflicts_with_replace_request",
        }

    # 7. 缺少可客观核验的目标文案（主观修饰词且无具体文本）
    if _detect_vague_missing_target_text(text):
        return {
            "blocked": True,
            "hard_block_proposal": False,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
            "detail": "vague_request_without_verifiable_target_text",
        }

    return {
        "blocked": False,
        "hard_block_proposal": False,
        "status": None,
        "stop_reason": None,
        "detail": None,
    }


def build_planning_correction_prompt(edit_mode):
    """构造受控、简短、明确标注来源的系统规划提醒（仅用于已核实证据后的有限 1 次纠正）。"""
    tool_name = "propose_description_append(suffix)" if edit_mode == "append" else "propose_description(new_value)"
    return (
        "[BoardGuard 系统规划提醒（非用户新增输入）]\n"
        f"注意：你当前可用的 {tool_name} 是只读规划工具，仅在本地生成待用户在桌面界面审批的修改计划，不会写入或修改真实工程；"
        "独立副本修改、保存、关闭重开与独立验收均在用户点击桌面「确认执行」后由本地系统自动完成。\n"
        f"如果当前用户需求、前提条件与已读取的工程属性证据均已充分明确，请直接调用 {tool_name} 提交正式待审批计划，"
        "不要只用文字或 Markdown 表格等待聊天确认。\n"
        "如果确实仍存在必要信息缺失、约束冲突、条件未满足、超出支持范围或用户要求暂停，请不要调用提议工具，直接用简洁中文说明具体原因。"
    )


def evaluate_text_only_reply(
    *,
    stage,
    user_task,
    assistant_content,
    edit_mode,
    current_value=None,
    correction_count=0,
    max_corrections=1,
    has_budget_for_followup=True,
    queries_verified=False,
):
    """综合评估模型纯文本回复，决定是触发至多 1 次受控纠正，还是按准确状态安全停止。

    返回 dict:
    - action: "correct" | "stop" | "budget_exhausted"
    - status: 停止时的任务状态
    - stop_reason: 停止原因常量
    - trigger_reason: 触发纠正的原因（仅 action == "correct"）
    - skipped_reason: 未触发纠正的原因（用于审计追溯）
    - stop_summary: 面向用户与日志的中文状态摘要
    """
    reply = (assistant_content or "").strip()
    guard = analyze_user_task_guards(user_task, current_value=current_value, edit_mode=edit_mode)

    # 1. 若用户任务本身命中护栏，任何阶段均禁止自动纠正，直接按准确语义安全停止。
    if guard["blocked"]:
        return {
            "action": "stop",
            "status": guard["status"],
            "stop_reason": guard["stop_reason"],
            "trigger_reason": None,
            "skipped_reason": f"user_guard:{guard['detail']}",
            "stop_summary": default_stop_summary(guard["stop_reason"]),
        }

    # 2. 尚未完成两步只读查询（find_component + get_attribute）时，绝不允许自动纠正。
    if stage != "NEED_PROPOSE" or not queries_verified:
        if _MODEL_GENUINE_BLOCKER_RE.search(reply):
            stop_reason = STOP_REASON_CLARIFICATION_REQUIRED
        else:
            stop_reason = STOP_REASON_MODEL_NO_TOOL_CALL
        return {
            "action": "stop",
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": stop_reason,
            "trigger_reason": None,
            "skipped_reason": f"queries_incomplete:{stage}",
            "stop_summary": default_stop_summary(stop_reason),
        }

    # 3. 已完成两步查询且用户护栏通过；检查模型本身是否指出了真实的阻塞/澄清原因。
    has_genuine_blocker = bool(_MODEL_GENUINE_BLOCKER_RE.search(reply))
    has_premature_confirm = bool(_MODEL_PREMATURE_CONFIRM_RE.search(reply))
    has_draft_plan = bool(_MODEL_DRAFT_PLAN_RE.search(reply))

    # 若模型明确报告真实阻塞（且并非单纯在索取“生成计划前的确认”），优先安全停止并澄清。
    if has_genuine_blocker and not (has_premature_confirm and has_draft_plan):
        return {
            "action": "stop",
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
            "trigger_reason": None,
            "skipped_reason": "model_reported_genuine_blocker",
            "stop_summary": default_stop_summary(STOP_REASON_CLARIFICATION_REQUIRED),
        }

    # 4. 已经执行过纠正（或显式关闭纠正），仍未提交有效工具调用 -> 不再重试，归入“未生成计划”。
    if correction_count >= max_corrections:
        if correction_count > 0:
            reason = STOP_REASON_MODEL_NO_PROPOSAL_AFTER_CORRECTION
            skipped = "max_corrections_reached"
        else:
            reason = STOP_REASON_MODEL_NO_PROPOSAL
            skipped = "correction_disabled"
        return {
            "action": "stop",
            "status": STATUS_PLAN_NOT_GENERATED,
            "stop_reason": reason,
            "trigger_reason": None,
            "skipped_reason": skipped,
            "stop_summary": default_stop_summary(reason),
        }

    # 5. 仅当模型回复呈现「提前确认 / 担心写入或验收权限 / 用文字或表格替代工具提议」特征时才触发受控纠正。
    if has_premature_confirm or has_draft_plan:
        trigger_reason = (
            "premature_confirmation_with_draft_plan"
            if (has_premature_confirm and has_draft_plan)
            else ("premature_confirmation_request" if has_premature_confirm else "text_draft_plan_without_tool_call")
        )
        if not has_budget_for_followup:
            return {
                "action": "budget_exhausted",
                "status": STATUS_FAILED,
                "stop_reason": "MAX_ROUNDS_EXCEEDED",
                "trigger_reason": trigger_reason,
                "skipped_reason": "max_rounds_budget_exhausted",
                "stop_summary": "已达到最大模型请求轮次限制，无法继续规划纠正；当前未生成计划，也未修改工程。",
            }
        return {
            "action": "correct",
            "status": None,
            "stop_reason": None,
            "trigger_reason": trigger_reason,
            "skipped_reason": None,
            "stop_summary": None,
        }

    # 6. 无法可靠判定为提前确认场景时，保守停止，绝不强迫模型提交提议。
    return {
        "action": "stop",
        "status": STATUS_NEEDS_CLARIFICATION,
        "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
        "trigger_reason": None,
        "skipped_reason": "reply_not_premature_confirmation",
        "stop_summary": default_stop_summary(STOP_REASON_CLARIFICATION_REQUIRED),
    }


def default_stop_summary(stop_reason):
    """各停止原因对应的标准中文说明（始终明确未修改工程、未生成可执行计划）。"""
    mapping = {
        STOP_REASON_PLAN_GENERATED: "已生成待用户确认的结构化修改计划，当前尚未修改工程。",
        STOP_REASON_CLARIFICATION_REQUIRED: "当前缺少明确可核验的信息或存在需要澄清的问题，未生成修改计划，也未修改工程。",
        STOP_REASON_CONTRADICTORY_CONSTRAINTS: "任务要求中存在互相矛盾的约束，已安全停止；请明确唯一意图后重试，当前未修改工程。",
        STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE: "普通文本中的确认/批准不构成工程写入授权；请在生成正式计划后通过桌面「确认执行」按钮审批。当前未修改工程。",
        STOP_REASON_READONLY_QUERY_ONLY: "本次任务为只读信息查询，未生成修改计划，也未修改工程。",
        STOP_REASON_USER_PAUSED_OR_CANCELLED: "已按你的要求暂停或取消规划，未生成修改计划，也未修改工程。",
        STOP_REASON_USER_CONDITION_NOT_MET: "工程当前实际状态不满足你指定的前提条件，已安全停止；未生成修改计划，未覆盖原值，未修改工程。",
        STOP_REASON_UNSUPPORTED_HARDWARE_TASK: "当前任务包含超出 BoardGuard 现阶段支持范围的硬件修改（目前仅支持单板单页原理图单个器件的 Description 说明字段），未降级为仅改说明，也未修改工程。",
        STOP_REASON_MODEL_NO_TOOL_CALL: "模型仅返回文字回复，未调用工程查询工具，未生成可确认计划，也未修改工程。",
        STOP_REASON_MODEL_NO_PROPOSAL: "模型已完成工程查询，但仅返回文字未调用正式计划工具（当前未启用自动规划提醒），尚未生成可执行修改计划；当前未修改工程。",
        STOP_REASON_MODEL_NO_PROPOSAL_AFTER_CORRECTION: "模型已完成工程查询，但经 1 次只读规划提醒后仍未调用正式计划工具，尚未生成可执行修改计划；当前未修改工程，可调整说明或更换模型后重试。",
        STOP_REASON_MODE_CONFLICT: "当前处于「追加说明」模式，与删除或覆盖原说明的要求存在冲突，未生成计划；如需整段替换请切换到替换模式，当前未修改工程。",
    }
    return mapping.get(stop_reason, "规划未生成可执行修改计划，当前未修改工程。")
