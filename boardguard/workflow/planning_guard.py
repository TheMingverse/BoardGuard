"""模型规划阶段第一层校验（用户需求与修改计划一致性）、语义护栏与受控纠正判定。

职责架构（统一解析 -> 充分性判断 -> 文本/提议共用校验，纯本地无外部模型依赖）：
1. `parse_user_requirement(user_task)`：一次性结构化提取用户明确约束、编辑方式意图、前提条件与目标文案规格；
2. `assess_planning_readiness(req, *, edit_mode, current_value)`：结合真实工程原值与界面模式，判定是否具备规划与自动纠正条件；
3. `evaluate_text_only_reply(...)`：模型仅回文字时，坚持「真实阻塞/歧义 > 提前确认」优先级，决定至多 1 次受控提醒或安全停止；
4. `validate_proposal_against_requirement(...)`：模型直接提议与纠正后提议共用同一校验入口，核对模式一致性、保留原文约束与明确目标文字逐字一致。

安全边界：
- 绝不解析模型文字方案生成修改计划，绝不悄悄篡改模型参数冒充合规；
- 禁止硬编码特定器件位号、个人测试文案、工程 UUID 或复核案例编号；
- 无法可靠确定唯一目标文字或存在真实歧义时，优先保守安全停止并向用户说明缺失项。
"""

from dataclasses import dataclass, field
import re
import unicodedata

from boardguard.workflow.literal_spans import (
    ISSUE_NESTED_QUOTE_AMBIGUITY,
    ISSUE_UNCLOSED_FENCE,
    ISSUE_UNCLOSED_QUOTE,
    SPAN_KIND_FENCE,
    SPAN_KIND_QUOTE,
    LiteralSpanExtractionResult,
    LiteralSpanIssue,
    extract_literal_spans,
    mask_literal_spans,
    replace_literal_spans_with_placeholders,
)
from boardguard.workflow.target_authorization import (
    AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY,
    AUTH_STATUS_AUTHORIZED,
    AUTH_STATUS_CONFLICT_WITH_PROTECTION,
    AUTH_STATUS_MULTIPLE_TARGETS,
    AUTH_STATUS_TARGET_MISSING,
    AUTH_STATUS_TARGET_MISMATCH,
    AUTH_STATUS_TARGET_UNSPECIFIED,
    _ATTR_AWARE_RIGHT_BOUND,
    authorize_target_action,
    find_all_refs_in_text,
    suggest_project_designators,
)

# 规划结果停止原因常量（供审计日志与桌面状态区分使用）
STOP_REASON_PLAN_GENERATED = "PLAN_GENERATED"
STOP_REASON_CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
STOP_REASON_MISSING_TARGET_TEXT = "MISSING_TARGET_TEXT"
STOP_REASON_AMBIGUOUS_USER_CHOICE = "AMBIGUOUS_USER_CHOICE"
STOP_REASON_AMBIGUOUS_TARGET_TEXT = "AMBIGUOUS_TARGET_TEXT"
STOP_REASON_TARGET_TEXT_MISMATCH = "TARGET_TEXT_MISMATCH"
STOP_REASON_TARGET_DESIGNATOR_MISMATCH = "TARGET_DESIGNATOR_MISMATCH"
STOP_REASON_TARGET_NOT_AUTHORIZED = "TARGET_NOT_AUTHORIZED"
STOP_REASON_UNVERIFIABLE_CONDITION = "UNVERIFIABLE_CONDITION"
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

# 任务终态常量（与既有 AWAITING_CONFIRMATION / NEEDS_CLARIFICATION / FAILED 保持兼容）
STATUS_AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
STATUS_NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
STATUS_READONLY_QUERY_COMPLETED = "READONLY_QUERY_COMPLETED"
STATUS_PLANNING_PAUSED = "PLANNING_PAUSED"
STATUS_CONDITION_NOT_MET = "CONDITION_NOT_MET"
STATUS_PLAN_NOT_GENERATED = "PLAN_NOT_GENERATED"
STATUS_OUT_OF_SCOPE = "OUT_OF_SCOPE"
STATUS_FAILED = "FAILED"

# ----------------------------------------------------------------------
# 通用词法与句法结构定义（严禁写入具体测试案例或特定器件位号）
# ----------------------------------------------------------------------

_CLAUSE_SPLIT_RE = re.compile(r"[\r\n。！？；;!?，,]+")
_BARE_DESIGNATOR_RE = re.compile(r"^[A-Za-z]{1,4}\d{1,5}[A-Za-z]?$")

# 字面量正文扫描与隔离统一由 boardguard.workflow.literal_spans.extract_literal_spans 承担。


# 独立段落引出句（例如“请首次填写以下备注：\n\n<目标正文>\n\n请严格遵守...”）
_BLOCK_INTRO_LINE_RE = re.compile(
    r"(?:以下|如下|下面(?:的)?|下列)[^\r\n：:]{0,24}[：:]\s*$"
    r"|(?:完整(?:文字|文本|内容)|目标(?:文字|文本|内容)|具体(?:文字|文本|内容)|"
    r"追加(?:内容|文字|文本|后缀)|替换(?:内容|文字|文本)|填写(?:内容|文字|文本|备注))[：:]\s*$"
)
_BLOCK_STOP_HEADER_RE = re.compile(
    r"^(?:请严格遵守|请遵守|请逐字|请直接|请先|如果|若|注意|要求|说明|约束|条件|\d+[.、)）]\s*)"
)

# 句子级保护与条件前缀
_CONDITIONAL_PREFIX_RE = re.compile(
    r"^(?:\d+[.、)）]\s*)?(?:当且仅当|仅当|只有当|只有在|仅在|如果|若|若是|假如|倘若|要是|当(?!前|然|初|时|中)|"
    r"一旦|遇到|如发现|前提(?:是|为|[：:])|条件(?:是|为|[：:])|需满足|需要满足|须满足|必须满足)"
)
_NEGATED_SCOPE_PREFIX_RE = re.compile(
    r"(?:不允许|不要|不得|严禁|禁止|切勿|不能|无需|不用|不涉及|不修改|不动|保持原样|保持不变|维持原样|不可修改|不可改动)"
)

# 1) 暂停 / 取消 / 禁止出方案 / 矛盾约束
_USER_PAUSE_PHRASES_RE = re.compile(
    r"(?:还没说完|还没有说完|话没说完|先听我说完|等我说完|先别急着出|先暂停|暂停一下|先停一下|先等等|"
    r"先暂缓|取消(?:本次|这次|当前|这个)?(?:任务|修改|改版|操作|计划|方案)|"
    r"放弃(?:本次|这次|当前)?(?:任务|修改|改版|计划|方案)|"
    r"终止(?:本次|这次|当前)?(?:任务|修改|改版|计划|方案)|"
    r"(?:先)?不改了|不用改了|别改了|作废(?:本次|这次)?(?:任务|计划))"
)
_USER_PROHIBIT_PLAN_RE = re.compile(
    r"(?:先别|别|不要|暂不|先不|禁止|切勿|不用|无需)(?:急着|再|给我|帮我)?(?:出|生成|拟|拟定|列出|提交|创建|做)"
    r"(?:任何|一份|一个)?(?:修改|变更|改版)?(?:方案|计划|提议)?"
)
_USER_PROHIBIT_TOUCH_RE = re.compile(r"(?:先别动工程|也别动工程|也不要动工程|也不要改工程|先别改工程|别动工程)")
_CONTRAST_CONJUNCTION_RE = re.compile(r"(?:但是|但|不过|可是|然而|同时又|又要求|顺手)")
_AFFIRMATIVE_PLAN_IMPERATIVE_RE = re.compile(
    r"(?:把|将|给).{0,24}(?:改成|改为|填成|写成|追加|更新为|替换为).{0,24}(?:计划|方案)|"
    r"(?:把|将).{0,16}(?:变更计划|修改计划|修改方案)(?:给我|帮我)?(?:列一下|列出|生成|写出来|提议)|"
    r"(?:请|帮我|顺手)(?:把|将|给)?.{0,20}(?:生成|列出|提交|拟定|拟一个)(?:修改|变更)?(?:计划|方案)"
)
_PROHIBITION_PREFIX_PAT = r"(?:不要|别|不得|严禁|禁止|切勿|不能|不可|勿|请勿|无需|不用|不允许|未授权)\s*(?:去)?"
_CHANGE_VERB_PAT = r"(?:修改|更改|改动|变更)"
_PROHIBIT_CHANGE_PAT = rf"{_PROHIBITION_PREFIX_PAT}{_CHANGE_VERB_PAT}"
_PROHIBIT_OBJECT_FIRST_PAT = rf"{_PROHIBITION_PREFIX_PAT}对.{{0,24}}(?:说明|Description|备注)\s*(?:进行)?{_CHANGE_VERB_PAT}"
_PROTECT_OTHER_DESCRIPTIONS_RE = re.compile(
    rf"(?:请\s*)?{_PROHIBIT_CHANGE_PAT}\s*(?:其他|其余|其它)\s*(?:器件|元件|对象)\s*的?\s*(?:说明|Description|备注)",
    re.IGNORECASE,
)
_NO_CHANGE_CONFLICT_RE = re.compile(
    r"保持.{0,12}(?:说明|Description).{0,6}(?:不变|原样)"
    rf"|{_PROHIBIT_CHANGE_PAT}.{{0,12}}(?:说明|Description|备注)|{_PROHIBIT_OBJECT_FIRST_PAT}",
    re.IGNORECASE,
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
    r"(?:看看|查看|查一下|查一查|查询|读取|读一下|读一读|只读|是什么|写了什么|写东西了吗|写内容了吗|"
    r"有没有写|有没有内容|是否为空|是不是空|是不是空的|能不能改|能否修改|可不可以改|原说明是什么|"
    r"当前说明是什么|现有说明是什么|原来的说明是什么|里写了什么|里面写了什么|告诉我写了什么)"
)
_CONCRETE_EDIT_DIRECTIVE_RE = re.compile(
    r"(?:填写|填入|填成|写成|追加|附加|拼接|末尾加|后面加|加上|补充为|补充成|"
    r"改为|改成|替换为|替换成|更新为|更新成|修改为|修改成|拟一个方案|拟定方案|拟定计划|生成.{0,8}(?:修改|变更)?计划|"
    r"(?:帮我|请)?改.{0,12}说明|(?:帮我|请)?修改.{0,12}(?:说明|Description))"
)
_CAPABILITY_QUESTION_RE = re.compile(r"(?:能不能|能否|可不可以|可以|是否可以|是否能).{0,4}(?:改|修改|填写|编辑)")

# 5) 工程状态前提条件（空值/非空/明确字面量比较/不可靠条件识别）
_COND_REQUIRE_EMPTY_RE = re.compile(
    r"(?:(?:如果|若|仅当|只有当|只有在|当且仅当|当(?!前)).{0,32}(?<![不非])(?:为空字符串|为空|是空的|确实为空|空白|没有内容|暂无内容)|"
    r"(?:已有非空内容|已有内容|不为空|非空).{0,20}(?:先?停止|不要覆盖|不覆盖|勿覆盖|取消|终止))"
)
_COND_REQUIRE_NONEMPTY_RE = re.compile(
    r"(?:如果|若|仅当|只有当|只有在|当且仅当|当(?!前)).{0,32}(?:非空|不为空(?:字符串)?|不是空的|已有非空内容|已有说明|已有内容)"
    r".{0,18}(?:才|再|就|则)?.{0,10}(?:追加|修改|更新|替换|生成)"
)
_SPAN_PLACEHOLDER_RE = re.compile(r"<<SPAN_(\d+)>>")
_COND_SEGMENT_SPLIT_RE = re.compile(r"[\r\n。！？；;!?，,（）()]+")
_STRONG_GATING_COND_START_RE = re.compile(
    r"^(?:\d+[.、)）]\s*)?(?:当且仅当|仅当|只有当|只有在|仅在|只有(?=.*(?:说明|Description|备注|原值|当前|现有|为空|非空|时))|"
    r"前提(?:是|为|[：:])|条件(?:是|为|[：:])|需满足|需要满足|须满足|必须满足)"
)
_ANY_COND_START_RE = re.compile(
    r"^(?:\d+[.、)）]\s*)?(?:当且仅当|仅当|只有当|只有在|仅在|只有(?=.*(?:说明|Description|备注|原值|当前|现有|为空|非空|时))|"
    r"如果|若|若是|假如|倘若|要是|当(?!前|然|初|时|中)|"
    r"前提(?:是|为|[：:])|条件(?:是|为|[：:])|需满足|需要满足|须满足|必须满足|"
    r"要求(?:当前|现有|原有?|原来)?(?:的)?(?:说明|Description|备注)(?:为|是|等于|必须|须|包含|不含|不为|不是|不等于|与|和|跟))"
)
_COND_ACTION_TAIL_RE = re.compile(
    r"(?:的时候|的情况下|的前提下|时)?"
    r"((?:才|再|就|则)(?:可以|能|允许|开始)?(?:给|把|将|对|在|向|为|去|帮我|请|先)?(?:进行)?(?:首次)?"
    r"(?:追加|附加|拼接|填写|填入|填成|写成|写入|改为|改成|替换为|替换成|更新为|更新成|修改为|修改成|补充|"
    r"生成|拟|执行|停止|不要|勿|取消|终止|跳过|放弃|告知|说明|提醒|询问).*)$"
)
_COND_TRAILING_TIME_EXEC_RE = re.compile(r"(?:的时候|的情况下|的前提下|时)(?:(?:才|再)?(?:执行|生效|操作|处理|进行|修改|改版|生效))?$")
_COND_STOP_BRANCH_RE = re.compile(
    r"(?:停止|不要覆盖|不覆盖|勿覆盖|不要改|不要修改|不修改|不予覆盖|取消|终止|跳过|放弃|退出|不执行|不出方案|不生成)"
)
_COND_SYSTEM_EXISTENCE_ONLY_RE = re.compile(
    r"(?:存在.{0,8}(?:说明|Description|属性)|已(?:经)?存在.{0,8}(?:说明|Description|属性)|"
    r"(?:属性|说明|Description|器件|位号).{0,6}(?:不存在|找不到|缺失|无法(?:可靠)?读取|读取失败|异常))"
)
_COND_META_SAFETY_RE = re.compile(
    r"(?:不存在|找不到|无法(?:可靠)?读取|读取失败|读不到|有歧义|存在歧义|不确定|冲突|矛盾|异常|错误|失败|"
    r"不满足|不符合|否则|否则请|其他情况|其余情况|如需|如果需要|如果方便)"
)
_COND_NON_DESC_FIELD_RE = re.compile(
    r"(?:阻值|容值|电感值|封装|型号|料号|采购号|采购料号|商品编号|立创编号|供应商编号|"
    r"引脚|网络|连线|导线|板框|布局|走线|铺铜|DRC|ERC|PCB|BOM|Value|Footprint|MPN)",
    re.IGNORECASE,
)
_COND_STATE_SUBJECT_RE = re.compile(r"(?:说明|Description|备注|属性|内容|原文|原值|当前值|现有|原来|状态|版本|格式|规范|一致)", re.IGNORECASE)
_COND_EMPTY_VALUE_RE = re.compile(r"(?<![不非])(?:确实)?(?:为空字符串|为空|是空的|是空字符串|为空白|空白|没有内容|暂无内容|无内容)")
_COND_NONEMPTY_VALUE_RE = re.compile(r"(?:非空|不为空字符串|不为空|不是空的|已有非空(?:内容|说明)?|已有(?:说明|内容))")
_COND_OP_NOT_EQUALS_RE = re.compile(
    r"(?:(?:不为|不是|不等于|并非|不同于)\s*<<SPAN_(\d+)>>|"
    r"(?:与|和|跟)\s*<<SPAN_(\d+)>>\s*(?:不一致|不同|不相等|不符|不匹配))"
)
_COND_OP_NOT_CONTAINS_RE = re.compile(r"(?:不包含|不含|没有包含|未包含|不含有|没有含有)\s*<<SPAN_(\d+)>>")
_COND_OP_CONTAINS_RE = re.compile(r"(?<![不未没])(?:包含|含有)\s*<<SPAN_(\d+)>>")
_COND_OP_EQUALS_RE = re.compile(
    r"(?:(?:等于|恰好为|恰好是|严格为|严格等于|确实为|确实是|目前为|目前是|当前为|当前是|现有为|现有是|"
    r"内容为|内容是|文字为|文本为|保持为|须为|必须为|应为|(?<![改填写换新修补设置不])为|(?<![不非])是)\s*<<SPAN_(\d+)>>|"
    r"(?:与|和|跟)\s*<<SPAN_(\d+)>>\s*(?:完全|严格)?(?:一致|相同|相等|相符|匹配))"
)
_COND_UNQUOTED_OR_RE = re.compile(r"(?:或者|还是|或)")
_OLD_VALUE_STATE_CUE_RE = re.compile(
    r"(?:已知|此前|之前|上次|查到|读到|读取到|核实到|确认到|看到|原本|本来|原始|原先|原来|原有|旧|当前|目前|现有|现在|原(?!因|件|理|则))"
)
_OLD_VALUE_EXPLICIT_MODIFIER_RE = re.compile(
    r"(?:原(?:有|来|先|始|本)?|旧|当前|目前|现有|现在|原本|本来|此前|之前|上次)"
)
_OLD_VALUE_TARGET_CONFLICT_RE = re.compile(
    r"(?:(?:新|最终|目标|期望|预期|待写入|待追加|待填写|待补充|待修改|修改后|更新后|替换后|追加后|补充后)(?:的)?(?:说明|备注|描述|Description|内容|文本|文字)"
    r"|(?:要|需|应|想|要求|希望|打算|准备|计划)(?:把|将|给|对)?[^，,。；;]{0,12}(?:改为|改成|替换为|替换成|更新为|更新成|修改为|修改成|填写为|填为|填成|写成|写为|追加|附加|拼接|补充|设为|设置为|写入)"
    r"|(?<!不要)(?<!不得)(?:改为|改成|替换为|替换成|更新为|更新成|修改为|修改成|填写为|填为|填成|写成|写为|追加|附加|拼接|补充为|补充成|设为|设置为|写入))"
)
_OLD_VALUE_UNCERTAIN_RE = re.compile(
    r"(?:大概|可能|好像|似乎|应该|估计|大约|疑似|或许|也许|约莫|不确定|印象中|记得|没准|说不定)"
)
_OLD_VALUE_SKIP_LEAD_RE = re.compile(r"(?:参考|参照|例如|比如|譬如|举例|不要|别|切勿|禁止|不得|不能|勿|请勿)")
_OLD_VALUE_DECL_SPAN_RE = re.compile(
    r"(?:(?P<noun_prefix>(?:原(?:有|来|先|始|本)?|旧|当前|目前|现有|现在|原本|本来|此前|之前|上次)?(?:的)?"
    r"(?:说明|备注|描述|Description|内容|文本|文字))"
    r"(?:\s*(?:大概|可能|好像|似乎|应该|估计|大约|疑似|或许|也许|约莫|不确定|印象中))?"
    r"\s*(?:(?P<op_non_eq>不为|不是|不等于|并非|不同于|不包含|不含|没有包含|未包含|不含有|没有含有|包含|含有)"
    r"|(?P<op_eq>写的是|内容为|内容是|文字为|文字是|文本为|文本是|等于|恰好为|恰好是|严格为|严格等于|"
    r"确实为|确实是|目前为|目前是|当前为|当前是|现有为|现有是|原本为|原本是|原来为|原来是|"
    r"(?<![改填写换新修补设置不])为|(?<![不非])是)"
    r"|[：:]|(?P<op_symbol>[=＝]))"
    r"\s*(?:<<SPAN_(?P<sid>\d+)>>)?)"
    r"|(?:(?P<noun_cmp>(?:原(?:有|来|先|始|本)?|旧|当前|目前|现有|现在|原本|本来|此前|之前|上次)?(?:的)?"
    r"(?:说明|备注|描述|Description|内容|文本|文字))"
    r"\s*(?:与|和|跟)\s*<<SPAN_(?P<sid_cmp>\d+)>>\s*(?:完全|严格)?(?P<cmp_tail>一致|相同|相等|相符|匹配|不一致|不同|不相等|不符|不匹配))"
)
# 仅完整的分隔格式描述属于背景。带有额外内容的无引号陈述仍需澄清。
_OLD_VALUE_FORMAT_RE = re.compile(
    r"(?:用|以|采用)(?:空格|分号|逗号|换行符?)(?:[或和、](?:空格|分号|逗号|换行符?))*"
    r"(?:分隔|隔开)(?:的(?:参数|内容|文本)?|后(?:保存|导出|生成)的)?"
)
_OLD_VALUE_APPOSITION_RE = re.compile(
    r"(?:(?P<old_lead>(?:原(?:有|来|先|始|本)?|旧|当前|目前|现有|现在|原本|原始)(?:的)?(?:说明|备注|描述|Description|内容|文本|文字)?)"
    r"\s*<<SPAN_(?P<sid1>\d+)>>\s*(?:(?:的)?(?:后面?|末尾|之后|结尾)|(?=替换为|替换成|改为|改成|更新为|更新成|修改为|修改成|变成|换为|换成))"
    r"|(?P<from_lead>从)\s*<<SPAN_(?P<sid2>\d+)>>\s*(?=替换为|替换成|改为|改成|更新为|更新成|修改为|修改成|变成|换为|换成))"
)
_OLD_VALUE_LIST_CONT_RE = re.compile(r"^\s*(?:或者|或|还是|/|、|和|与|及|以及)\s*<<SPAN_(\d+)>>")
_OLD_VALUE_PARTIAL_TAIL_RE = re.compile(r"^\s*(?:的(?:前半|后半|一部|部分|后缀|前缀|开头|结尾|末尾|片段)|里|中)")

# 5b) 器件位号角色区分（修改对象 vs 保护对象 vs 只读查询对象 vs 引用正文）
_DESIGNATOR_EXCEPTION_SPAN_RE = re.compile(r"除(?:了)?[^，,。！？；;]{1,28}(?:以外|之外|外)")
_DESIGNATOR_SUBSPLIT_RE = re.compile(
    # 句尾的禁令修饰前面的对象，如“某器件的说明禁止更改”，不能切断两者。
    rf"(?!(?:请)?{_PROHIBIT_CHANGE_PAT}$)"
    r"(?=(?:但|但是|而|不过|并|并且|且|同时)?(?:请)?(?:保持|维持|保护|锁定|冻结|不要|不得|禁止|严禁|请勿|切勿|不可|不允许|别|勿))"
    r"|(?=(?:但|但是|而|不过|并|并且|且|同时)?(?:只|仅)(?:改|修改|更新|替换|编辑|追加|填写|给|把|将|对|在|允许修改))"
)
_NON_DESC_FIELD_ONLY_RE = re.compile(
    r"(?:阻值|容值|电感值|封装|型号|料号|采购号|采购料号|商品编号|立创编号|供应商编号|"
    r"位号|引脚|网络|连线|导线|位置|布局|走线|板框|PCB|BOM|Value|Footprint|MPN|其他属性|其它属性)",
    re.IGNORECASE,
)
_PROTECT_STRONG_RE = re.compile(
    r"(?:保持.{0,24}(?:不变|原样|不动|原状)|维持.{0,24}(?:不变|原样|不动|原状)|保留.{0,12}(?:不动|原样|不变)|"
    r"(?:保护|锁定|冻结)|"
    rf"{_PROHIBIT_CHANGE_PAT}|{_PROHIBIT_OBJECT_FIRST_PAT}|"
    rf"{_PROHIBITION_PREFIX_PAT}(?:改|动|触碰|覆盖|更新|替换|编辑|操作|追加|填写)|"
    r"(?:不动|不变|保持原样|保持不变|维持原样|不可修改|不可改动|不改|勿改|勿动|禁止修改|不得修改|禁止改动|不得改动))"
)
_PRESERVE_ORIG_FOR_APPEND_RE = re.compile(
    r"保留.{0,16}(?:原(?:来|有|先)?的?(?:说明|备注|文本|文字|内容|Description)|原文)(?!.{0,6}(?:不动|不变|原样))"
)
_EDIT_DIRECTIVE_FOR_REF_RE = re.compile(
    r"(?:(?:只|仅|单独|专门|仅限|仅允许)?(?:修改|改动|改|更新|替换|编辑|填写|填入|填成|写成|写入|追加|附加|拼接|补充|设为|设置为)|"
    r"(?:只|仅)(?:给|把|将|对|在)|末尾加|后面加|末尾添加|后面添加|加上|改为|改成|替换为|替换成|更新为|更新成|修改为|修改成)"
)
_QUERY_DIRECTIVE_FOR_REF_RE = re.compile(
    r"(?:只读|查看|查一下|查一查|查找|查询|读一下|读一读|读取|检查|看看|确认一下|核对一下)"
)
_REFERENCE_ONLY_FOR_REF_RE = re.compile(
    r"(?:参考|参照|对比|对照|模仿|按照|仿照|相邻|靠近|并联|串联|连接)"
)
_GENERIC_REF_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:R|C|U|L|Q|D|J|F|K|Y|T|P|SW|TP|FB|CN|LED|CON)\d{1,5}[A-Za-z]?)(?![A-Za-z0-9_])"
)
# 显式标明“位号/器件/元件”的缺失目标位号（允许任意 1~4 字母前缀 + 1~5 位数字）
_EXPLICIT_LABELLED_REF_RE = re.compile(
    r"(?:位号|器件位号|元件位号|器件|元件)(?:为|是|[：:])?\s*([A-Za-z]{1,4}\d{1,5}[A-Za-z]?)(?![A-Za-z0-9_.-])"
)
# 指令正文（引号外）中裸写的常见 EDA 器件位号：排除型号、料号、版本号、电介质代码（X7R/C0G）、电气单位与记录编号
_STANDARD_REF_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?:"
    r"(?:IC|SW|TP|FB|CN|JP|RN|RV|VR|ZD|CR|BT|BZ|LS|MK|SP|NT|MH|FD|"
    r"LED|CON|BAT|ANT|TVS|ESD|OSC|PWR|REG|KEY|BTN|USB|XTAL|FUSE|CONN|TEST)"
    r"(?:0|[1-9]\d{0,3})"
    r"|(?:U|Q|D)(?:0|[1-9]\d{0,3})[A-Da-d]?"
    r"|(?:R|C|L|J|F|K|Y|T|S|X|Z|B|H|M)(?:0|[1-9]\d{0,3})"
    r")"
    r"(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)
_NON_DESIGNATOR_LEFT_RE = re.compile(
    r"(?:型号|料号|采购号|采购料号|立创编号|立创料号|商品编号|供应商编号|"
    r"物料编码|编码|记录编号|编号|批次号?|版本号?|版本|封装|MPN|BOM|LCSC|SKU|P/N|PN)\s*(?:为|是|[：:=])?\s*$",
    re.IGNORECASE,
)
_REF_PREFIX_SPLIT_RE = re.compile(r"^([A-Za-z]+)(\d+)([A-Za-z]*)$")

# 6) 用户编辑方式显式要求（用于 P1 双向模式冲突校验）
_EXPLICIT_REPLACE_STRONG_RE = re.compile(
    r"(?:不要保留原|不保留原|整条替换|整段替换|完全替换|整体替换|清空原?(?:有|来)?说明|"
    r"删除原?(?:有|来)?说明|删掉原(?:有|来)?说明|覆盖原(?:有|来)?说明|替换原(?:有|来)?说明)"
)
_EXPLICIT_REPLACE_SOFT_RE = re.compile(
    r"(?:(?:说明|Description|备注)[^\r\n，,。！？；;]{0,12}(?:替换为|替换成|改为|改成|更新为|更新成|写成|填成))"
    r"|(?:把原(?:来|有|先)的?.{0,24}(?:替换为|替换成|改为|改成))"
)
_EXPLICIT_APPEND_STYLE_RE = re.compile(
    r"(?:保留原(?:文|有|来)?|末尾追加|后面追加|末尾加上|后面加上|追加到(?:原)?(?:说明|备注)?末尾|"
    r"在(?:原)?(?:说明|Description|备注)?(?:后|后面|末尾)(?:追加|添加|加上|补充|拼接)|"
    r"(?:说明|Description|备注)(?:的)?(?:末尾|后面)?(?:仅|只)?追加|"
    r"(?:^|[\s，,。；;])(?:仅|只)?追加)"
)
_EXPLICIT_INITIAL_FILL_RE = re.compile(r"(?:首次填写|首次填入|为空时(?:才)?(?:填写|填成|追加)|是空的.{0,12}(?:填成|填写))")

# 7) 用户未决选择 / 歧义与模糊修饰
_USER_DEFERRED_DECISION_RE = re.compile(
    r"(?:(?:具体)?(?:哪个|哪一个|哪条|哪种|选哪个|用哪个|加哪个|填哪个|改哪个|怎么写)[^\r\n，,。！？；;]{0,12}"
    r"(?:等我决定|由我决定|我再决定|稍后决定|还没定|还没选好|再定|待定|看情况))"
    r"|(?:(?:我)?(?:还|尚)?(?:没|未)(?:选好|决定好|想好|确定好)(?:具体)?(?:方案|内容|文案|文字|用哪个|选哪个)?)"
    r"|(?:(?:具体|最终)(?:文案|文字|内容|方案)(?:等我|待我|由我)(?:决定|定|选|确定))"
    r"|(?:等我(?:稍后|回头|一会儿)?(?:再)?(?:决定|选定|确认选哪个))"
)
_CHOICE_CONNECTOR_BETWEEN_SPANS_RE = re.compile(r"^\s*(?:或者|或|还是|/|、|要么)\s*$")
_EITHER_PREFIX_RE = re.compile(r"(?:要么|在|从|选|二选一|三选一)\s*$")
_AND_CONNECTOR_AMBIG_RE = re.compile(r"^\s*(?:和|与|及|、)\s*$")

# 主观润色/无具体可核验文字表达
_VAGUE_MODIFIER_RE = re.compile(
    r"(?:专业一点|更专业|规范一点|更规范|详细一点|更详细|清楚一点|清晰一点|好看一点|"
    r"完善一下|优化一下|润色一下|美化一下|改好一点|写好一点|补全一下|补得专业|写得专业|"
    r"整理得好看|随便写|看着写|自行发挥|帮我想一个|写得更好|合适的信息|呼吸慢一点)"
)

# 语法级泛指占位名词（如“一条备注”“点说明”“合适的信息”“<位号> 说明”，非具体字面内容）
_GENERIC_PLACEHOLDER_TARGET_RE = re.compile(
    r"^(?:[A-Za-z]{1,4}\d{1,5}[A-Za-z]?\s*的?\s*)?"
    r"(?:一[条段句个份点些位]|几[条段句个字]|一?点|一些|部分|多行(?:中文)?|保护|适当(?:的)?|合适(?:的)?|相关(?:的)?|必要(?:的)?|专业(?:一点|的)?|新(?:的)?)?"
    r"(?:原(?:有|来)?)?(?:说明|备注|描述|信息|文字|文本|内容|文案|注释|后缀|字段|属性|Description)"
    r"(?:文字|文本|内容|信息)?$",
    re.IGNORECASE,
)

# 引号前后的语义角色提示（区分原值、目标值、禁止写入、举例、元标识）
_OLD_VALUE_LEFT_RE = re.compile(
    r"(?:原(?:来|有|先|始)?(?:的)?(?:说明|文本|文字|内容)?|当前(?:的)?(?:说明|文本|文字|内容)?|从|把原(?:来|有)的?|将原(?:来|有)的?)\s*$"
)
_OLD_VALUE_RIGHT_RE = re.compile(r"^\s*(?:替换为|替换成|改为|改成|更新为|更新成|修改为|修改成|变成|换为|换成)")
_FORBIDDEN_LEFT_RE = re.compile(r"(?:不要|别|切勿|禁止|不得|不能|勿)(?:写成|写为|填成|填为|改为|改成|包含|出现|写|用)\s*$")
_EXAMPLE_LEFT_RE = re.compile(r"(?:例如|比如|举例(?:如|说)?|譬如|像|好比|参考(?:文字|文案|内容)?(?:如)?)\s*$")
_CONDITION_LEFT_RE = re.compile(
    r"(?:等于|恰好为|恰好是|严格为|严格等于|确实为|确实是|目前为|目前是|当前为|当前是|现有为|现有是|"
    r"不为|不是|不等于|不包含|不含|包含|含有|(?<![改填写换新修补设置不])为|(?<![不非])是)\s*$"
)
_META_LEFT_RE = re.compile(r"(?:位号(?:为)?|器件(?:为)?|字段(?:为)?|属性(?:为)?|模式(?:为)?|点击|按钮)\s*$")
_META_RIGHT_RE = re.compile(r"^\s*(?:字段|属性|模式|按钮|器件|位号)")
_TARGET_ASSIGN_LEFT_RE = re.compile(
    r"(?:追加|附加|拼接|填入|填写|填成|填为|写成|写为|写入|改为|改成|替换为|替换成|"
    r"更新为|更新成|修改为|修改成|补充为|补充成|设为|设置为|"
    r"(?:完整|具体|目标)?(?:文字|文本|内容|后缀|备注|说明)(?:为|是|[：:]))\s*$"
)
_FORBID_LEADING_SPACE_RE = re.compile(
    r"(?:紧跟原文|无前导空格|不要空格|"
    r"(?:不要|别|不得|严禁|禁止|切勿|勿|无需|不用|不)(?:额外)?(?:添加|增加|增删|加|留|带|插入?)(?:任何|前导)?(?:半角|英文|ASCII|ascii|全角|中文)?空格)"
)
_FORBID_NEWLINE_SEP_RE = re.compile(
    r"(?:不要|别|不得|严禁|禁止|切勿|勿|无需|不用|不)(?:额外)?(?:先)?(?:添加|增加|加|插入?)?(?:任何|前导)?(?:换行符?|另起一行|新起一行)"
)
_FORBID_SEMICOLON_SEP_RE = re.compile(
    r"(?:不要|别|不得|严禁|禁止|切勿|勿|无需|不用|不)(?:额外)?(?:用|以|添加|增加|加|插入?)(?:任何|前导)?(?:英文|半角|ASCII|ascii|中文|全角)?分号(?:分隔|隔开)?"
)
_FORBID_ANY_SEP_RE = re.compile(
    r"(?:不要|别|不得|严禁|禁止|切勿|勿|无需|不用|不)(?:额外)?(?:用|以|添加|增加|加|插入?)(?:任何)?分隔符"
)
# 子句级否定作用域判定：识别否定词及其作用域终止边界（不再依赖固定字符窗口长度）
_SEP_NEGATION_MARKER_RE = re.compile(
    r"(?:不要|别|不得|严禁|禁止|切勿|不能|不可|勿|请勿|无需|不用|不必|无须|不额外|"
    r"不(?:再)?(?:需要|添加|增加|加|留|带|插|补|用)|无(?:需|须|前导))"
)
_SEP_NEG_SCOPE_TERMINATOR_RE = re.compile(
    r"(?:而是|但是|但|不过|可是|然而|反而|改用|改为|换成|"
    r"(?:修改|改动|删改|删除|覆盖|替换|动|碰)(?:原(?:有|来|先)?(?:的)?(?:说明|内容|文本|文字|描述|工程|其他|其余)|[A-Za-z]{1,4}\d{1,5})\s*(?:并|并且|且|再|然后|接着|随后|同时)?)"
)
# 已完成否定分隔符短语后紧跟并列连词（无明确转折词、无第二次否定）：独立总数/区间约束可开启新约束，普通分隔动作则否定范围歧义须澄清
_SEP_COMPLETED_SEP_CONJ_RE = re.compile(
    r"(?:空格|分号|换行符?|分隔符)(?:分隔|隔开|分开|连接|衔接)?\s*(?:并且|且|并|同时)"
)
# 三分语义证据：区分「明确既有背景」「强顺序/位置/总数新增动作」「祈使/处置框架」与「混合/省略不确定」
_SEP_BG_STATE_EVIDENCE_RE = re.compile(
    r"(?:(?:原(?:有|来|先|始)?|旧)(?:的)?(?:说明|备注|描述|内容|文本|文字|参数|格式|字段|Description)(?!(?:的)?(?:末尾|后|后面|之前|前面)))"
    r"|(?:(?:说明|备注|描述|内容|文本|文字|参数|格式|字段|Description)(?:里|中|内|来说|而言)?\s*"
    r"(?:目前|当前|现在|原本|原来|本来|原先|本身|默认|已有|已经|是|为|有|含|包含))"
    r"|(?:(?:说明|备注|描述|内容|文本|文字|参数|格式|字段|Description)(?:里|中|内)\s*(?:一共|总共|共(?:计|有)))"
    r"|(?:对(?:于)?[^，,。！？；;\r\n]{1,28}(?:来说|而言))"
    r"|(?:(?:目前|当前|现在|原本|原来|本来|原先|本身|默认|已有|已经)(?:是|为|用|以|采用|保留|含|包含|有))"
)
_SEP_CONTRAST_SUBSPLIT_RE = re.compile(r"(?=(?:但是|但|不过|可是|然而))")
_SEP_LEADING_POS_PAT = r"(?:前导|前置|开头|最前面|前面|追加前|前缀)"
_SEP_IMPERATIVE_FRAME_RE = re.compile(
    r"(?:^(?:给|把|将|而是|改用|改为|换成)|"
    r"(?:请|帮我|帮忙|麻烦)(?:给|把|将|先|用|以)|"
    r"(?:请|帮我|帮忙|麻烦)对(?![^，,。！？；;\r\n]{0,28}(?:来说|而言)))"
)
_SEP_CLAUSE_EDIT_VERB_RE = re.compile(r"(?:追加|附加|拼接|补充|写入|填写|填入)")
_SEP_COND_TAIL_FALLBACK_RE = re.compile(r"(?:的时候|的情况下|的前提下|时)?((?:才|再|就|则).*)$")

# 组合式分隔符数量、宽度与总数/额外语义词素（统一支持空格/换行/分号及数字间空白）
_SEP_COUNT_NUM_PAT = r"(?:\d+|[零一二两三四五六七八九十]|单)"
_SEP_COUNT_OPT_PAT = rf"(?:{_SEP_COUNT_NUM_PAT}\s*个?|个)"
_SEP_WIDTH_MOD_PAT = r"(?:半角|英文|ASCII|ascii|全角|中文)"
_SEP_EXTRA_CUE_PAT = r"(?:额外(?:再|多|先)?|另外(?:再|多|先)?|再额外|再多|多(?:加|添|补)|引号(?:内容|正文)?前(?:面)?(?:再|额外|另外)?)"
_SEP_TOTAL_CUE_PAT = r"(?:总共|一共|总计|合计|最终(?:共|总共|一共|保留)?|共(?:计|保留|为|有)?)"
_SEP_VAGUE_NUM_PAT = (
    r"(?:\d+\s*(?:[-~～到至]|或者|还是|或)\s*\d+|"
    r"[零一二两三四五六七八九]\s*(?:[-~～到至]|或者|还是|或)\s*[一二两三四五六七八九]|"
    r"(?:至少|不少于|不低于|超过|大于|高于|最多|至多|不超过|不多于|小于|低于|约|大约|大概)\s*(?:\d+|[零一二两三四五六七八九十])|"
    r"(?:\d+|[零一二两三四五六七八九十])\s*个?\s*(?:以上|以下|左右)|"
    r"一两|一二|两三|二三|三四|四五|多个|几个|若干|一些|数个|多少)"
)
_SEP_EXTRA_PREFIX_RE = re.compile(rf"(?:{_SEP_EXTRA_CUE_PAT})\s*$")
_SEP_EXTRA_INLINE_RE = re.compile(rf"(?:{_SEP_EXTRA_CUE_PAT})")
_SEP_TOTAL_INLINE_RE = re.compile(rf"(?:{_SEP_TOTAL_CUE_PAT})")
_SEP_OPT_LEAD_ADJ_PAT = r"(?:\s*前导(?:的)?)"
_SEP_UNIT_MOD_PAT = (
    rf"(?:\s*(?:{_SEP_TOTAL_CUE_PAT}|{_SEP_EXTRA_CUE_PAT}))?"
    rf"{_SEP_OPT_LEAD_ADJ_PAT}?"
    rf"(?:"
    rf"\s*{_SEP_COUNT_OPT_PAT}{_SEP_OPT_LEAD_ADJ_PAT}?(?:\s*{_SEP_WIDTH_MOD_PAT}(?:\s*的)?)?{_SEP_OPT_LEAD_ADJ_PAT}?"
    rf"|\s*{_SEP_WIDTH_MOD_PAT}(?:\s*的)?{_SEP_OPT_LEAD_ADJ_PAT}?(?:\s*{_SEP_COUNT_OPT_PAT})?{_SEP_OPT_LEAD_ADJ_PAT}?"
    rf")?"
)
_SEP_PRE_POS_PAT = rf"(?:先|(?:前面|最前面|开头|末尾|后面|之间|原文后|原说明后|说明后)(?:先)?|{_SEP_EXTRA_CUE_PAT})"
_SEP_ADD_VERB_PAT = r"(?:添?加|补充?|插入?|留|打|(?<![追附增])加(?:上)?)"
_SEP_TOTAL_ACTION_PAT = (
    rf"(?:(?:保证|确保|保持|保留|使|让|控制(?:在|为)?|设为|设置为|调整为|统一为)\s*)?"
    rf"{_SEP_LEADING_POS_PAT}\s*(?:{_SEP_TOTAL_CUE_PAT})\s*(?:保留|保持|为|有|添?加|含)?"
)
_SEP_TOTAL_PRE_UNIT_PAT = (
    rf"(?:(?:保证|确保|保持|使|让|控制(?:在|为)?|设为|设置为|调整为|统一为)\s*)?"
    rf"(?:{_SEP_TOTAL_CUE_PAT})\s*(?:保留|保持|为|有|添?加|含)?"
)
_SEP_APPEND_FOLLOW_RE = re.compile(r"^\s*(?:后再?|再|然后|接着)?\s*(?:追加|附加|拼接|补充|写入|填写|填入|加上)")
_SEP_STRONG_ADD_ACTION_RE = re.compile(
    rf"(?:先(?:添?加|补|插入?|换|空|用|以)|另起一行|新起一行|新开一行|起新行|"
    rf"(?:额外|另外)(?:再|多|先)?(?:添?加|补|插入?|用|以|加)|"
    rf"(?:与原|和原)[^，,。！？；;\r\n]{{0,8}}之间|"
    rf"(?:原说明后|原文后|说明后|末尾|后面|开头|最前面)(?:先)?(?:添?加|补充?|插入?|留|打|空|(?<![追附增])加(?:上)?)|"
    rf"(?:分隔|隔开|分开|连接|衔接)后\s*(?:再|然后|接着)?\s*(?:追加|附加|拼接|补充|写入|填写|填入)|"
    rf"{_SEP_TOTAL_ACTION_PAT}|"
    rf"{_SEP_TOTAL_PRE_UNIT_PAT}(?:{_SEP_UNIT_MOD_PAT})\s*(?:前导|前置)|"
    rf"前置\s*{_SEP_COUNT_OPT_PAT})"
)
_SEP_UNRESOLVED_TOTAL_OR_LEADING_RE = re.compile(
    rf"(?:(?:{_SEP_TOTAL_CUE_PAT})\s*(?:保留|保持|为|有|添?加|含)?\s*(?:(?:{_SEP_VAGUE_NUM_PAT})\s*个?|{_SEP_COUNT_OPT_PAT})?\s*(?:{_SEP_WIDTH_MOD_PAT})?\s*(?:前导|前置)?\s*(?:空格|分号|换行符?|分隔符))"
    rf"|(?:(?:前导|前置)\s*(?:{_SEP_TOTAL_CUE_PAT})?\s*(?:保留|保持|为|有|添?加|含)?\s*(?:(?:{_SEP_VAGUE_NUM_PAT})\s*个?|{_SEP_COUNT_OPT_PAT})\s*(?:{_SEP_WIDTH_MOD_PAT})?\s*(?:空格|分号|换行符?|分隔符))"
)
_SEP_UNRESOLVED_MOD_CHAR_PAT = (
    r"(?:(?!(?:<<SPAN|追加|附加|拼接|补充|写入|填写|填入|检查|核对|查看|确认|保持|保留|原样|"
    r"说明|描述|备注|内容|文字|文本|不要|不得|严禁|禁止|切勿|不能|不可|勿|无需|不用|不必|无须|"
    r"且|并且|但是|但|不过|而是))[^，,。！？；;\r\n])"
)
_SEP_UNRESOLVED_EXPLICIT_ADD_RE = re.compile(
    rf"(?:(?:{_SEP_PRE_POS_PAT}){_SEP_ADD_VERB_PAT}{_SEP_UNRESOLVED_MOD_CHAR_PAT}{{0,16}}(?:空格|分号|换行符?|分隔符))"
    rf"|(?:前置(?:{_SEP_ADD_VERB_PAT})?{_SEP_UNRESOLVED_MOD_CHAR_PAT}{{0,16}}(?:空格|分号|换行符?|分隔符))"
    rf"|(?:(?<![追附增])(?:添?加|加上|加|插入?){_SEP_UNRESOLVED_MOD_CHAR_PAT}{{0,16}}(?:空格|分号|换行符?|分隔符)(?=\s*(?:分隔|隔开|分开|作为分隔符?|作分隔符?|后再?|再|然后|接着)))"
    rf"|(?:(?:用|以|使用|通过){_SEP_UNRESOLVED_MOD_CHAR_PAT}{{0,16}}(?:空格|分号|换行符?|分隔符)(?:分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?))"
)
_SEP_UNRESOLVED_MOD5_PREFIX_RE = re.compile(
    rf"(?:(?:{_SEP_PRE_POS_PAT}){_SEP_ADD_VERB_PAT}|前置|用|以|使用|通过|(?<![追附增])(?:添?加|加上|加|插入?))"
    rf"{_SEP_UNRESOLVED_MOD_CHAR_PAT}{{1,12}}$"
)
_SEP_CN_NUMERAL_MAP = {
    "零": 0,
    "单": 1,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_SEP_MAX_EXPLICIT_COUNT = 16

_SEP_CHOICE_RE = re.compile(
    rf"(?:(?:用|以|使用|通过|先(?:添?加|补|插入?|(?<![追附增])加(?:上)?)?|前面(?:先)?(?:添?加|(?<![追附增])加)?|(?<![追附增])(?:添加|加上|加))\s*"
    rf"(?:{_SEP_COUNT_OPT_PAT})?\s*"
    rf"(?:(?:{_SEP_WIDTH_MOD_PAT})?(?:空格|换行符?|分号|分隔符)|<<SPAN_\d+>>)"
    rf"\s*(?:或者|还是|或|/|、)\s*"
    rf"(?:{_SEP_COUNT_OPT_PAT})?\s*"
    rf"(?:(?:{_SEP_WIDTH_MOD_PAT})?(?:空格|换行符?|分号|分隔符)|<<SPAN_\d+>>)"
    rf"(?:\s*(?:分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?|后再?|再|然后|接着))?)"
    rf"|(?:先(?:加\s*(?:{_SEP_COUNT_OPT_PAT})?\s*(?:{_SEP_WIDTH_MOD_PAT})?空格|换(?:一|1)?行|另起一行|加\s*(?:{_SEP_COUNT_OPT_PAT})?\s*(?:{_SEP_WIDTH_MOD_PAT})?分号)"
    rf"\s*(?:或者|还是|或)\s*"
    rf"(?:先)?(?:加\s*(?:{_SEP_COUNT_OPT_PAT})?\s*(?:{_SEP_WIDTH_MOD_PAT})?空格|换(?:一|1)?行|另起一行|加\s*(?:{_SEP_COUNT_OPT_PAT})?\s*(?:{_SEP_WIDTH_MOD_PAT})?分号))"
    r"|(?:(?:英文|半角|ASCII|ascii)\s*(?:或者|还是|或|/)\s*(?:中文|全角)\s*(?:分号|空格))"
    r"|(?:(?:中文|全角)\s*(?:或者|还是|或|/)\s*(?:英文|半角|ASCII|ascii)\s*(?:分号|空格))"
)
_SEP_CONFLICT_CONJ_RE = re.compile(
    rf"(?:用|以|使用|通过|先(?:添?加|补|插入?|(?<![追附增])加(?:上)?))\s*"
    rf"(?:{_SEP_COUNT_OPT_PAT})?\s*(?:(?:{_SEP_WIDTH_MOD_PAT})?(?:空格|换行符?|分号)|<<SPAN_\d+>>)"
    rf"\s*(?:和|与|及|以及|并|并且|同时)\s*"
    rf"(?:{_SEP_COUNT_OPT_PAT})?\s*(?:(?:{_SEP_WIDTH_MOD_PAT})?(?:空格|换行符?|分号)|<<SPAN_\d+>>)"
)
_SEP_VAGUE_RE = re.compile(
    r"(?:(?:先|(?:前面|末尾|后面|开头|之间)(?:先)?|前置)(?:添?加|补|插入?|(?<![追附增])加(?:上)?)?\s*(?:一个|1\s*个|个|点|些|适当(?:的)?|合适(?:的)?)?分隔符(?!\s*<<SPAN_\d+>>))"
    r"|(?:(?:用|以|使用|通过)\s*(?:一个|1\s*个|适当(?:的)?|合适(?:的)?|某[个种])?分隔符(?:分隔|隔开|分开|连接|衔接))"
    rf"|(?:(?:先|(?:前面|末尾|后面|开头|之间)(?:先)?|{_SEP_TOTAL_ACTION_PAT}|{_SEP_TOTAL_PRE_UNIT_PAT}|前置|前导)(?:添?加|补|插入?|(?<![追附增])加(?:上)?)?\s*(?:{_SEP_VAGUE_NUM_PAT})\s*个?\s*(?:{_SEP_WIDTH_MOD_PAT})?\s*(?:前导|前置)?\s*(?:空格|分号|换行符?|分隔符))"
    rf"|(?:(?:{_SEP_VAGUE_NUM_PAT})\s*个?\s*(?:{_SEP_WIDTH_MOD_PAT})?\s*(?:前导|前置)\s*(?:空格|分号|换行符?|分隔符))"
    r"|(?:(?:先|(?:前面|末尾|后面|开头|之间)(?:先)?)(?:空一行|空一空行|空两行|空几行|换(?:多|几|若干)行))"
)
_QUOTED_SEP_RE = re.compile(
    rf"(?P<verb>用|以|使用|通过|"
    rf"(?:{_SEP_PRE_POS_PAT})(?:添?加|补充?|插入?|(?<![追附增])加(?:上)?)|"
    rf"前置|(?<![追附增填改换更修])(?:添加|加上|加|补|插入?))"
    rf"\s*(?P<count>{_SEP_COUNT_OPT_PAT})?"
    rf"\s*(?P<label>{_SEP_OPT_LEAD_ADJ_PAT}?(?:\s*{_SEP_WIDTH_MOD_PAT}(?:\s*的)?)?{_SEP_OPT_LEAD_ADJ_PAT}?(?:分号|空格|换行符?|分隔符))?"
    r"\s*<<SPAN_(?P<sid>\d+)>>"
    r"(?:\s*(?P<tail>分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?|后再?|再|然后|接着))?"
)
_SPACE_SEP_RE = re.compile(
    rf"(?:(?:{_SEP_PRE_POS_PAT}){_SEP_ADD_VERB_PAT}(?P<mod1>{_SEP_UNIT_MOD_PAT})\s*空格)"
    rf"|(?:{_SEP_TOTAL_ACTION_PAT}(?P<mod_tot>{_SEP_UNIT_MOD_PAT})\s*空格)"
    rf"|(?:{_SEP_TOTAL_PRE_UNIT_PAT}(?P<mod_tot2>{_SEP_UNIT_MOD_PAT}\s*(?:前导|前置)(?:的)?(?:\s*{_SEP_WIDTH_MOD_PAT}(?:\s*的)?)?)\s*空格)"
    rf"|(?:前置(?P<mod1b>{_SEP_UNIT_MOD_PAT})\s*空格)"
    rf"|(?:(?:{_SEP_PRE_POS_PAT})空\s*(?P<kcnt>{_SEP_COUNT_OPT_PAT})\s*格)"
    rf"|(?:(?:用|以|使用|通过)(?P<mod3>{_SEP_UNIT_MOD_PAT})\s*空格(?:分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?)(?P<post3>后)?)"
    rf"|(?:(?<![追附增])(?:添?加|加上|加|补|插入?)(?P<mod4>{_SEP_UNIT_MOD_PAT})\s*空格(?:分隔|隔开|分开|作为分隔符?|作分隔符?|后再?|再|然后|接着))"
    rf"|(?:(?P<mod5>{_SEP_UNIT_MOD_PAT})\s*空格(?:分隔|隔开)(?P<post5>后再?|再|后)?)"
)
_NEWLINE_SEP_RE = re.compile(
    rf"(?:(?:{_SEP_PRE_POS_PAT})(?:换(?:一|1|个)?行|另起一行|新起一行|新开一行))"
    r"|(?:(?:另起一行|新起一行|新开一行|起新行))"
    r"|(?:换(?:一|1)?行(?:后再?|再|然后|接着)(?:追加|附加|拼接|补充|写入|填写|填入|添加|加上|写|填|加))"
    rf"|(?:(?:{_SEP_PRE_POS_PAT}){_SEP_ADD_VERB_PAT}(?P<mod1>{_SEP_UNIT_MOD_PAT})\s*换行符?)"
    rf"|(?:{_SEP_TOTAL_ACTION_PAT}(?P<mod_tot>{_SEP_UNIT_MOD_PAT})\s*换行符?)"
    rf"|(?:{_SEP_TOTAL_PRE_UNIT_PAT}(?P<mod_tot2>{_SEP_UNIT_MOD_PAT}\s*(?:前导|前置)(?:的)?)\s*换行符?)"
    rf"|(?:前置(?P<mod1b>{_SEP_UNIT_MOD_PAT})\s*换行符?)"
    rf"|(?:(?:用|以|使用|通过)(?P<mod3>{_SEP_UNIT_MOD_PAT})\s*换行符?(?:分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?)(?P<post3>后)?)"
    rf"|(?:(?<![追附增])(?:添?加|加上|加|补|插入?)(?P<mod4>{_SEP_UNIT_MOD_PAT})\s*换行符?(?:分隔|隔开|分开|作为分隔符?|作分隔符?|后再?|再|然后|接着))"
    rf"|(?:(?P<mod5>{_SEP_UNIT_MOD_PAT})\s*换行符?(?:分隔|隔开)(?P<post5>后再?|再|后)?)"
)
_SEMICOLON_SEP_RE = re.compile(
    rf"(?:(?:{_SEP_PRE_POS_PAT}){_SEP_ADD_VERB_PAT}(?P<mod1>{_SEP_UNIT_MOD_PAT})\s*分号)"
    rf"|(?:{_SEP_TOTAL_ACTION_PAT}(?P<mod_tot>{_SEP_UNIT_MOD_PAT})\s*分号)"
    rf"|(?:{_SEP_TOTAL_PRE_UNIT_PAT}(?P<mod_tot2>{_SEP_UNIT_MOD_PAT}\s*(?:前导|前置)(?:的)?(?:\s*{_SEP_WIDTH_MOD_PAT}(?:\s*的)?)?)\s*分号)"
    rf"|(?:前置(?P<mod1b>{_SEP_UNIT_MOD_PAT})\s*分号)"
    rf"|(?:(?:用|以|使用|通过)(?P<mod3>{_SEP_UNIT_MOD_PAT})\s*分号(?:分隔|隔开|分开|连接|衔接|作为分隔符?|作分隔符?)(?P<post3>后)?)"
    rf"|(?:(?<![追附增])(?:添?加|加上|加|补|插入?)(?P<mod4>{_SEP_UNIT_MOD_PAT})\s*分号(?:分隔|隔开|分开|作为分隔符?|作分隔符?|后再?|再|然后|接着))"
    rf"|(?:(?P<mod5>{_SEP_UNIT_MOD_PAT})\s*分号(?:分隔|隔开)(?P<post5>后再?|再|后)?)"
)

# 行内无引号目标提取（在无引号、无独立段落时解析如“填成 I2C 上拉”“替换为 新说明”“说明（Description）为：【标签】正文。，其余保持原样”）
_INLINE_COLON_TARGET_RE = re.compile(
    r"(?:(?:说明|备注|Description)(?:（[^）\r\n]{1,20}）|\([^)\r\n]{1,20}\))?\s*(?:为|改为|改成|替换为|替换成|填成|填写为|写成)|"
    r"(?:填写|填入|追加|替换为|改为|改成|写入)[^，,。！？；;：\r\n]{0,12}(?:为|如下|内容))\s*[：:]\s*"
    r"([^\r\n]+?)(?=(?:[，,]\s*(?:其余|其他|先|等|请|不要|不得|不允许|禁止|仅|只|并)|[\r\n]|$))"
)
_INLINE_TARGET_AFTER_VERB_RE = re.compile(
    r"(?:追加|附加|拼接|填入|填写|填成|填为|写成|写为|替换为|替换成|改为|改成|更新为|更新成|修改为|修改成|补充为|补充成)"
    r"([ \t]*[^\r\n，,。！？；;：:]{1,80})"
)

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

# 9) 模型回复语义信号：真实阻塞/歧义（严格高于提前确认措辞）
_MODEL_GENUINE_BLOCKER_RE = re.compile(
    r"(?:缺少(?:具体|目标|明确|必要)|未提供(?:具体|目标|明确)|未指定(?:具体|目标)|"
    r"请提供(?:具体|明确|要|您要|你要)?[^\r\n，,。！？]{0,12}(?:文案|文本|内容|说明|位号|文字)|"
    r"请补充(?:具体|明确)?[^\r\n，,。！？]{0,12}(?:文案|文本|内容|说明|位号|文字)|"
    r"请明确(?:指定|选择|提供|说明|告知)|请选择|选哪(?:个|一个|条)|追加[^\r\n，,。！？]{1,12}还是|"
    r"具体文案|具体内容是什么|需要您提供|需要你提供|请指定要修改哪个器件|缺少目标位号|"
    r"存在歧义|有歧义|语义模糊|无法确定(?:目标|要填写|要追加|具体)|暂时无法确定|互相矛盾|约束冲突|要求冲突|要求矛盾|"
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


@dataclass
class LiteralSpan:
    start: int
    end: int
    raw: str
    inner: str
    kind: str  # "fence" | "quote" | "bracket"
    has_leading_space_before: bool = False
    role: str = "unclassified"  # target_value | old_value | forbidden_value | example_value | meta_ref | condition_value | separator_value | choice_option | unclassified
    delimiter_style: str = ""
    is_multiline: bool = False


@dataclass
class LeadingSeparatorSpec:
    status: str = "NONE"  # "NONE" | "EXACT" | "CONFLICT" | "AMBIGUOUS"
    separator: str | None = None
    kind: str | None = None  # "space" | "newline" | "semicolon" | "quoted_literal" | None
    explicit_width: str | None = None  # "half" | "full" | "explicit_literal" | "unspecified" | None
    unit_char: str | None = None
    count: int | None = None
    explicit_total: bool = False
    explicit_extra: bool = False
    forbidden_kinds: tuple[str, ...] = ()
    zero_total_kinds: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    detail: str | None = None


@dataclass
class TargetTextSpec:
    status: str  # "EXACT" | "AMBIGUOUS_OPTIONS" | "MISSING" | "UNPARSABLE_MULTI_QUOTES" | "LITERAL_SPAN_AMBIGUOUS"
    value: str | None = None
    body_value: str | None = None
    body_accepted_values: tuple[str, ...] = ()
    leading_separator: str | None = None
    accepted_values: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    extraction_method: str | None = None
    detail: str | None = None


@dataclass
class PreconditionSpec:
    kind: str = "none"
    # "none" | "require_empty" | "require_nonempty" | "require_equals" | "require_not_equals"
    # | "require_contains" | "require_not_contains" | "unverifiable"
    expected_value: str | None = None
    subject_designator: str | None = None
    clause: str | None = None
    detail: str | None = None


@dataclass
class DesignatorScope:
    editable_designators: tuple[str, ...] = ()
    existing_editable_designators: tuple[str, ...] = ()
    missing_editable_designators: tuple[str, ...] = ()
    protected_designators: tuple[str, ...] = ()
    query_designators: tuple[str, ...] = ()
    condition_designators: tuple[str, ...] = ()
    reference_designators: tuple[str, ...] = ()
    quoted_only_designators: tuple[str, ...] = ()
    missing_instruction_designators: tuple[str, ...] = ()
    conflicting_designators: tuple[str, ...] = ()
    all_instruction_designators: tuple[str, ...] = ()


@dataclass
class UserRequirement:
    raw_text: str
    stripped_text: str
    instruction_text: str = ""
    placeholder_text: str = ""
    spans: list[LiteralSpan] = field(default_factory=list)
    block_text: str | None = None
    block_range: tuple[int, int] | None = None
    pause_or_cancel: bool = False
    pause_detail: str | None = None
    contradiction: bool = False
    contradiction_detail: str | None = None
    out_of_scope: bool = False
    out_of_scope_detail: str | None = None
    chat_approval_only: bool = False
    chat_approval_detail: str | None = None
    readonly_query_only: bool = False
    precondition: str | None = None  # 向后兼容简写："require_empty" | "require_nonempty" | ... | None
    precondition_spec: PreconditionSpec = field(default_factory=PreconditionSpec)
    designator_scope: DesignatorScope = field(default_factory=DesignatorScope)
    requested_edit_style: str = "unspecified"  # "replace_strong" | "replace_soft" | "append" | "initial_fill" | "unspecified"
    has_vague_modifier: bool = False
    user_deferred_decision: bool = False
    forbid_leading_space: bool = False
    leading_separator_spec: LeadingSeparatorSpec = field(default_factory=LeadingSeparatorSpec)
    target_text_spec: TargetTextSpec = field(default_factory=lambda: TargetTextSpec(status="MISSING"))
    literal_span_result: LiteralSpanExtractionResult | None = None
    literal_span_issues: tuple[LiteralSpanIssue, ...] = ()
    literal_span_reliable: bool = True


def _split_clauses(text):
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(text or "") if part and part.strip()]


def _has_negation_before(clause, pos, window=14):
    start = max(0, pos - window)
    prefix = clause[start:pos]
    return bool(_NEGATED_SCOPE_PREFIX_RE.search(prefix))


def _convert_parsed_literal_spans(parsed_spans):
    """将 literal_spans.ParsedLiteralSpan 转换为规划护栏内部使用的可变角色 LiteralSpan。"""
    return [
        LiteralSpan(
            **sp.to_legacy_dict(),
            delimiter_style=sp.delimiter_style,
            is_multiline=sp.is_multiline,
        )
        for sp in parsed_spans
    ]


def _extract_standalone_block(text, *, span_result=None):
    """提取无引号独立引出句后的多行/单行正文段落（如「请首次填写以下备注：\n\n<正文>\n\n请严格遵守...」）。

    优先级约束：
    - 绝不截断或劫持引号/围栏代码块内部文本，也绝不掩盖未闭合或同类型嵌套歧义引号与围栏；
    - 仅当引出句位于字面量正文外部、且后续段落本身并非由引号/围栏界定时，才作为无引号独立段落提取；
    - 返回 (block_text, start_idx, end_idx) 或 (None, None, None)，保留块内空格与换行。
    """
    if not text or "\n" not in text:
        return None, None, None

    probe = span_result if span_result is not None else extract_literal_spans(text)
    lines = text.splitlines(keepends=True)
    offsets = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    for idx, line in enumerate(lines):
        stripped_line = line.strip()
        if not stripped_line:
            continue
        intro_match = _BLOCK_INTRO_LINE_RE.search(stripped_line)
        if not intro_match:
            continue

        lead_ws = len(line) - len(line.lstrip())
        intro_abs_start = offsets[idx] + lead_ws + intro_match.start()
        intro_abs_end = offsets[idx] + lead_ws + intro_match.end()
        if any(sp.start < intro_abs_end and sp.end > intro_abs_start for sp in probe.spans):
            continue
        if any(
            issue.code in (ISSUE_UNCLOSED_QUOTE, ISSUE_UNCLOSED_FENCE, ISSUE_NESTED_QUOTE_AMBIGUITY)
            and issue.start <= intro_abs_end
            for issue in probe.issues
        ):
            continue

        body_start_idx = idx + 1
        while body_start_idx < len(lines) and not lines[body_start_idx].strip():
            body_start_idx += 1
        if body_start_idx >= len(lines):
            continue
        first_body_line = lines[body_start_idx]
        first_body = first_body_line.strip()
        first_body_nonws_offset = offsets[body_start_idx] + (len(first_body_line) - len(first_body_line.lstrip()))
        if first_body.startswith("```"):
            continue
        if _BLOCK_STOP_HEADER_RE.search(first_body):
            continue
        if any(
            sp.kind in (SPAN_KIND_QUOTE, SPAN_KIND_FENCE) and sp.start <= first_body_nonws_offset < sp.end
            for sp in probe.spans
        ):
            continue
        if any(
            issue.start <= first_body_nonws_offset < max(issue.end, issue.start + 1)
            or issue.start == first_body_nonws_offset
            for issue in probe.issues
        ):
            continue

        body_end_idx = body_start_idx
        while body_end_idx < len(lines):
            cur = lines[body_end_idx]
            if not cur.strip():
                break
            if body_end_idx > body_start_idx and _BLOCK_STOP_HEADER_RE.search(cur.strip()):
                break
            body_end_idx += 1

        raw_block = "".join(lines[body_start_idx:body_end_idx])
        block_val = raw_block[:-2] if raw_block.endswith("\r\n") else (raw_block[:-1] if raw_block.endswith("\n") else raw_block)
        if block_val.strip():
            start_offset = offsets[body_start_idx]
            end_offset = offsets[body_end_idx - 1] + len(lines[body_end_idx - 1])
            if any(
                sp.start < end_offset
                and sp.end > start_offset
                and (sp.is_multiline or not (start_offset <= sp.start and sp.end <= end_offset))
                for sp in probe.spans
            ):
                continue
            if any(
                issue.start < end_offset and max(issue.end, issue.start + 1) > start_offset
                for issue in probe.issues
            ):
                continue
            return block_val, start_offset, end_offset
    return None, None, None


def _extract_literal_spans(text, *, masked_ranges=()):
    """统一委托 literal_spans.extract_literal_spans 扫描字面量片段，完整保留空格、换行、大小写与标点。"""
    result = extract_literal_spans(text or "", masked_ranges=masked_ranges)
    return _convert_parsed_literal_spans(result.spans)


def _is_single_line_bare_designator_quote(sp):
    return (
        sp.kind == "quote"
        and not sp.is_multiline
        and "\n" not in sp.inner
        and "\r" not in sp.inner
        and bool(_BARE_DESIGNATOR_RE.match(sp.inner.strip()))
    )


def _build_stripped_text(text, spans, block_range, *, keep_short_designator=False, meta_only_designator=False):
    """屏蔽已提取的字面量与目标正文段落，防止目标文字内部的“不要修改/确认/封装”等词误触发护栏或泄露为修改位号。"""
    masked_ranges = (block_range,) if block_range is not None else ()
    if not keep_short_designator and not meta_only_designator:
        return mask_literal_spans(text or "", spans, masked_ranges=masked_ranges, replacement=" ")

    pieces = []
    masked = []
    if block_range is not None:
        masked.append((block_range[0], block_range[1], " "))
    for sp in spans:
        if meta_only_designator:
            if sp.role == "meta_ref" and _is_single_line_bare_designator_quote(sp):
                masked.append((sp.start, sp.end, f" {sp.inner.strip()} "))
            else:
                masked.append((sp.start, sp.end, " "))
        elif keep_short_designator and _is_single_line_bare_designator_quote(sp):
            masked.append((sp.start, sp.end, f" {sp.inner.strip()} "))
        else:
            masked.append((sp.start, sp.end, " "))
    masked.sort(key=lambda item: item[0])

    cursor = 0
    for s, e, repl in masked:
        if s < cursor:
            continue
        pieces.append(text[cursor:s])
        pieces.append(repl)
        cursor = e
    pieces.append(text[cursor:])
    return "".join(pieces)


def _build_placeholder_text(text, spans, block_range):
    """委托 literal_spans 将已识别字面量与独立正文段替换为 <<SPAN_i>> / <<BLOCK>>，避免内部标点与控制词破坏外层子句切分。"""
    masked_ranges = (block_range,) if block_range is not None else ()
    return replace_literal_spans_with_placeholders(
        text or "",
        spans,
        masked_ranges=masked_ranges,
        block_placeholder=" <<BLOCK>> ",
    )

def _find_refs_in_text(text, project_designators=None):
    """提取文本中出现的所有候选器件位号（提供工程位号清单时严格按工程清单匹配，兼容 `<位号>.Description` 属性表达）。"""
    if not text:
        return []
    if project_designators:
        known = [str(ref).strip() for ref in project_designators if isinstance(ref, str) and str(ref).strip()]
        hits = []
        for ref in sorted(dict.fromkeys(known), key=len, reverse=True):
            left_bound = r"(?<![A-Za-z0-9_])" if ("-" in ref or "." in ref) else r"(?<![A-Za-z0-9_.-])"
            pat = re.compile(rf"{left_bound}{re.escape(ref)}{_ATTR_AWARE_RIGHT_BOUND}", re.IGNORECASE)
            for m in pat.finditer(text):
                hits.append((m.start(), m.end(), ref))
        hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        return hits
    hits = []
    for m in _GENERIC_REF_TOKEN_RE.finditer(text):
        hits.append((m.start(), m.end(), m.group(0)))
    return hits


def _find_all_refs_in_text(text, project_designators=None):
    """委托 target_authorization 模块提取工程内位号、属性引用与缺失/自定义目标标识。"""
    return find_all_refs_in_text(text, project_designators=project_designators)


def _suggest_project_designators(missing_refs, project_designators, *, limit=6):
    """委托 target_authorization 模块筛选同前缀候选器件，仅供提示参考，绝不自动替换。"""
    return suggest_project_designators(missing_refs, project_designators, limit=limit)


def _invert_precondition_kind(kind):
    mapping = {
        "require_empty": "require_nonempty",
        "require_nonempty": "require_empty",
        "require_equals": "require_not_equals",
        "require_not_equals": "require_equals",
        "require_contains": "require_not_contains",
        "require_not_contains": "require_contains",
    }
    return mapping.get(kind, kind)


def _is_stop_branch_clause(text):
    if not text or not _COND_STOP_BRANCH_RE.search(text):
        return False
    cleaned = re.sub(
        r"(?:不要|别|不得|禁止|切勿|勿|不)(?:重复|再|继续|擅自)?(?:修改|改动|改|覆盖|追加|填写|更新|替换|写入|执行)",
        " ",
        text,
    )
    return not bool(_CONCRETE_EDIT_DIRECTIVE_RE.search(cleaned))


def _extract_declarative_old_values(seg, spans, project_designators=None, *, before_append=False):
    """识别非条件句中用户明确陈述的原说明/旧值（仅标记 role="old_value" 并生成待核对约束，绝不猜测目标正文）。"""
    results = []
    consumed_ends = []

    def _collect_refs(text_slice):
        refs = []
        for _, _, ref, _ in _find_all_refs_in_text(text_slice, project_designators):
            if not any(existing.casefold() == ref.casefold() for existing in refs):
                refs.append(ref)
        return refs

    def _mark_chained_old_spans(first_sid, tail_text):
        chained = [first_sid]
        pos = 0
        while True:
            cm = _OLD_VALUE_LIST_CONT_RE.match(tail_text[pos:])
            if not cm:
                break
            next_sid = int(cm.group(1))
            chained.append(next_sid)
            pos += cm.end()
        if len(chained) > 1:
            for c_sid in chained:
                if 0 <= c_sid < len(spans) and spans[c_sid].role == "unclassified":
                    spans[c_sid].role = "old_value"
        return len(chained) > 1

    # A) 陈述句形式：如“已知 C2 原说明为“旧值””“C2 当前说明是“旧值””“原说明：“旧值””
    prev_end = 0
    for m in _OLD_VALUE_DECL_SPAN_RE.finditer(seg):
        if m.start() < prev_end:
            continue
        local_prefix = seg[prev_end : m.start()].strip()
        noun_group = "noun_prefix" if m.group("noun_prefix") else "noun_cmp"
        noun_text = m.group(noun_group)
        full_prefix = f"{local_prefix}{noun_text}".strip()
        sid_str = m.group("sid") or m.group("sid_cmp")
        op = m.group("op_eq") or ""
        # “原说明为…”或“说明原来是…”缺少引号时，即使同句前面有追加动作也不能跳过。
        explicit_unquoted = sid_str is None and (
            _OLD_VALUE_EXPLICIT_MODIFIER_RE.search(noun_text) or _OLD_VALUE_STATE_CUE_RE.search(op)
        )
        if not explicit_unquoted:
            if _OLD_VALUE_SKIP_LEAD_RE.search(local_prefix) or _OLD_VALUE_TARGET_CONFLICT_RE.search(full_prefix):
                continue
            if not _OLD_VALUE_STATE_CUE_RE.search(full_prefix):
                # 后面另有追加请求时，不能忽略前一句的说明，也不能拿它充当追加正文。
                if before_append and op in ("是", "为") and _DESCRIPTION_NOUN_RE.search(noun_text):
                    refs = _collect_refs(seg[prev_end : m.end(noun_group)])
                    if refs:
                        results.append(PreconditionSpec(
                            kind="unverifiable", clause=seg, detail="ambiguous_description_statement",
                            subject_designator=refs[0] if len(refs) == 1 else None,
                        ))
                continue

        tail = seg[m.end() :]
        # 保留“位号.Description”的原始边界，避免插入空格后丢失旧值所属的器件。
        refs = _collect_refs(seg[prev_end : m.end(noun_group)])
        subj_ref = refs[0] if len(refs) == 1 else None
        if sid_str is None or m.group("op_symbol"):
            # 仅描述分隔格式时不主张具体旧值。“为空”则必须核实严格空字符串。
            if op.endswith(("是", "为")) and _OLD_VALUE_FORMAT_RE.fullmatch(tail):
                continue
            if op.endswith("为") and tail in ("空", "空字符串") and subj_ref and not _OLD_VALUE_UNCERTAIN_RE.search(seg):
                results.append(PreconditionSpec(
                    kind="require_empty", expected_value="", subject_designator=subj_ref,
                    clause=seg, detail="explicit_require_empty",
                ))
                continue
            # 无可靠字面量边界或使用未支持的等号语法时，不能忽略前提或猜测正文。
            results.append(PreconditionSpec(
                kind="unverifiable", subject_designator=subj_ref, clause=seg,
                detail="unquoted_or_ambiguous_precondition",
            ))
            continue
        sid = int(sid_str)
        if not (0 <= sid < len(spans)) or spans[sid].role != "unclassified":
            continue
        old_clause = seg[prev_end : m.end()].strip()
        spans[sid].role = "old_value"
        prev_end = m.end()
        consumed_ends.append((m.start(), m.end()))

        if len(refs) > 1:
            _mark_chained_old_spans(sid, tail)
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=None, clause=old_clause, detail="multi_component_precondition"))
            continue
        if _mark_chained_old_spans(sid, tail):
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=subj_ref, clause=old_clause, detail="multiple_old_value_candidates"))
            continue
        if _OLD_VALUE_UNCERTAIN_RE.search(old_clause):
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=subj_ref, clause=old_clause, detail="uncertain_old_value_statement"))
            continue
        cmp_tail = m.group("cmp_tail") or ""
        if m.group("op_non_eq") or cmp_tail in ("不一致", "不同", "不相等", "不符", "不匹配") or _OLD_VALUE_PARTIAL_TAIL_RE.match(tail):
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=subj_ref, clause=old_clause, detail="non_exact_old_value_statement"))
            continue
        results.append(PreconditionSpec(kind="require_equals", expected_value=spans[sid].inner, subject_designator=subj_ref, clause=old_clause, detail="explicit_old_value_statement"))

    # B) 同位语/成对替换形式：如“把 C2 原说明“原说明;”后面追加“ / 新备注””“把 C2 的说明从“旧值”改为“新值””
    for m in _OLD_VALUE_APPOSITION_RE.finditer(seg):
        if any(cs <= m.start() < ce for cs, ce in consumed_ends):
            continue
        sid_str = m.group("sid1") if m.group("sid1") is not None else m.group("sid2")
        sid = int(sid_str)
        if not (0 <= sid < len(spans)) or spans[sid].role != "unclassified":
            continue
        left_slice = seg[: m.start()].strip()
        if _OLD_VALUE_SKIP_LEAD_RE.search(left_slice[-18:]):
            continue
        lead_text = m.group("old_lead") or m.group("from_lead") or ""
        if m.group("from_lead") and not _DESCRIPTION_NOUN_RE.search(left_slice) and not _DESCRIPTION_NOUN_RE.search(seg[m.end() :]):
            continue
        refs = _collect_refs(left_slice + " " + lead_text)
        subj_ref = refs[0] if len(refs) == 1 else None
        spans[sid].role = "old_value"
        old_clause = seg[: m.end()].strip()
        if len(refs) > 1:
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=None, clause=old_clause, detail="multi_component_precondition"))
            continue
        if _OLD_VALUE_UNCERTAIN_RE.search(left_slice):
            results.append(PreconditionSpec(kind="unverifiable", subject_designator=subj_ref, clause=old_clause, detail="uncertain_old_value_statement"))
            continue
        results.append(PreconditionSpec(kind="require_equals", expected_value=spans[sid].inner, subject_designator=subj_ref, clause=old_clause, detail="explicit_old_value_statement"))

    return results


def _extract_precondition(raw_text, placeholder_text, spans, project_designators=None):
    """基于占位文本结构化提取前提条件（空值/非空/明确字面量比较/不可靠条件）。

    同步将已确认用于条件比较的字面量片段标记为 `role = "condition_value"`，避免其被误当目标写入内容。
    """
    segments = [seg.strip() for seg in _COND_SEGMENT_SPLIT_RE.split(placeholder_text or "") if seg and seg.strip()]
    # 引号和独立正文已被占位，正文内的“追加”不会触发旧值检查。
    last_append = max((i for i, seg in enumerate(segments) if "追加" in seg), default=-1)
    extracted = []
    prev_was_existence_cond = False

    for idx, seg in enumerate(segments):
        next_seg = segments[idx + 1] if idx + 1 < len(segments) else ""
        is_cond_start = bool(_ANY_COND_START_RE.search(seg))
        is_bare_nonempty_stop = bool(
            re.match(r"^(?:已有非空(?:内容|说明)?|已有内容|不为空|非空).{0,16}(?:停止|不要覆盖|不覆盖|勿覆盖|取消|终止)", seg)
        )
        is_bare_empty_stop = bool(
            re.match(r"^(?:为空字符串|为空|是空的|空白|没有内容).{0,16}(?:停止|不要修改|不修改|取消|终止)", seg)
        )
        is_continued_empty_after_existence = bool(
            prev_was_existence_cond and re.match(r"^(?:但|且|并且|而且|同时)", seg) and (_COND_EMPTY_VALUE_RE.search(seg) or _COND_NONEMPTY_VALUE_RE.search(seg))
        )

        if not (is_cond_start or is_bare_nonempty_stop or is_bare_empty_stop or is_continued_empty_after_existence):
            prev_was_existence_cond = False
            extracted.extend(_extract_declarative_old_values(
                seg, spans, project_designators=project_designators, before_append=idx < last_append,
            ))
            continue

        # 拆出同一分句内的条件主体与后置动作（例如“仅当 <位号> 的现有说明为<<SPAN_0>>时才追加<<SPAN_1>>”）
        tail = ""
        cond_body = seg
        tail_match = _COND_ACTION_TAIL_RE.search(seg)
        if tail_match:
            cond_body = seg[: tail_match.start()].strip()
            tail = tail_match.group(1).strip()
        else:
            cond_body = _COND_TRAILING_TIME_EXEC_RE.sub("", seg).strip()

        is_stop_branch = bool(
            _is_stop_branch_clause(tail)
            or (not tail and _is_stop_branch_clause(seg))
            or (
                not tail
                and not _STRONG_GATING_COND_START_RE.search(seg)
                and _is_stop_branch_clause(next_seg)
            )
        )

        # 特殊情形：如“如果该器件已经存在说明属性”（紧接“但目前内容确实为空”）属于系统可核验的存在性前提
        if (
            _COND_SYSTEM_EXISTENCE_ONLY_RE.search(cond_body)
            and not _COND_EMPTY_VALUE_RE.search(cond_body)
            and not _COND_NONEMPTY_VALUE_RE.search(cond_body)
            and not _SPAN_PLACEHOLDER_RE.search(cond_body)
        ):
            prev_was_existence_cond = True
            continue
        prev_was_existence_cond = False

        # 纯系统安全兜底句（如“如果目标属性不存在或无法可靠读取则停止”“若遇到歧义请询问”“否则请停止”）
        cond_span_ids = [int(m.group(1)) for m in _SPAN_PLACEHOLDER_RE.finditer(cond_body)]
        has_empty_kw = bool(_COND_EMPTY_VALUE_RE.search(cond_body))
        has_nonempty_kw = bool(_COND_NONEMPTY_VALUE_RE.search(cond_body))
        if (
            not cond_span_ids
            and not has_empty_kw
            and not has_nonempty_kw
            and _COND_META_SAFETY_RE.search(cond_body)
            and (is_stop_branch or not _STRONG_GATING_COND_START_RE.search(seg))
        ):
            continue

        # 混合安全兜底句（如“如果目标属性不存在、已有非空内容或者无法可靠读取，则停止并说明原因”）
        if not cond_span_ids and has_nonempty_kw and not has_empty_kw and is_stop_branch and _COND_META_SAFETY_RE.search(cond_body):
            extracted.append(
                PreconditionSpec(
                    kind="require_empty",
                    expected_value="",
                    subject_designator=None,
                    clause=seg,
                    detail="stop_if_nonempty",
                )
            )
            continue

        # 提取条件子句中提到的器件位号（保留工程内及工程外明确位号，用于核对跨器件或缺失器件前提）
        cond_refs = []
        for _, _, ref, _ in _find_all_refs_in_text(cond_body, project_designators):
            if not any(existing.casefold() == ref.casefold() for existing in cond_refs):
                cond_refs.append(ref)
        subj_ref = cond_refs[0] if len(cond_refs) == 1 else None

        # 1) 多器件条件或非 Description 硬件属性条件 -> 当前单器件 Description 读回无法可靠核验
        if len(cond_refs) > 1:
            for sid in cond_span_ids:
                spans[sid].role = "condition_value"
            extracted.append(
                PreconditionSpec(
                    kind="unverifiable",
                    subject_designator=None,
                    clause=seg,
                    detail="multi_component_precondition",
                )
            )
            continue

        if _COND_NON_DESC_FIELD_RE.search(cond_body) and not _DESCRIPTION_NOUN_RE.search(cond_body):
            for sid in cond_span_ids:
                spans[sid].role = "condition_value"
            extracted.append(
                PreconditionSpec(
                    kind="unverifiable",
                    subject_designator=subj_ref,
                    clause=seg,
                    detail="non_description_precondition_field",
                )
            )
            continue

        # 2) 条件体含多个字面量（如“仅当现有说明为‘A’或‘B’时”或复合条件）-> 无法按单值精确核对，请求澄清
        if len(cond_span_ids) >= 2:
            for sid in cond_span_ids:
                spans[sid].role = "condition_value"
            extracted.append(
                PreconditionSpec(
                    kind="unverifiable",
                    subject_designator=subj_ref,
                    clause=seg,
                    detail="compound_or_multi_value_condition",
                )
            )
            continue

        # 3) 条件体含恰好 1 个字面量片段：核对精确比较算子
        if len(cond_span_ids) == 1:
            sid = cond_span_ids[0]
            spans[sid].role = "condition_value"
            # 检查字面量外部是否还混有未界定二选一/复合逻辑（如“为空或等于‘X’”）
            body_without_span = _SPAN_PLACEHOLDER_RE.sub(" ", cond_body)
            if _COND_UNQUOTED_OR_RE.search(body_without_span):
                extracted.append(
                    PreconditionSpec(
                        kind="unverifiable",
                        subject_designator=subj_ref,
                        clause=seg,
                        detail="compound_or_multi_value_condition",
                    )
                )
                continue

            matched_op = None
            if _COND_OP_NOT_EQUALS_RE.search(cond_body):
                matched_op = "require_not_equals"
            elif _COND_OP_NOT_CONTAINS_RE.search(cond_body):
                matched_op = "require_not_contains"
            elif _COND_OP_CONTAINS_RE.search(cond_body):
                matched_op = "require_contains"
            elif _COND_OP_EQUALS_RE.search(cond_body):
                matched_op = "require_equals"

            if matched_op is None:
                extracted.append(
                    PreconditionSpec(
                        kind="unverifiable",
                        subject_designator=subj_ref,
                        clause=seg,
                        detail="unsupported_condition_operator",
                    )
                )
                continue

            if is_stop_branch:
                matched_op = _invert_precondition_kind(matched_op)

            extracted.append(
                PreconditionSpec(
                    kind=matched_op,
                    expected_value=spans[sid].inner,
                    subject_designator=subj_ref,
                    clause=seg,
                    detail=f"explicit_{matched_op}",
                )
            )
            continue

        # 4) 条件体不含字面量片段：先检查空值/非空，再识别不可靠或未界定的门控条件
        if has_nonempty_kw and not has_empty_kw:
            op_kind = "require_empty" if is_stop_branch else "require_nonempty"
            extracted.append(
                PreconditionSpec(
                    kind=op_kind,
                    expected_value="" if op_kind == "require_empty" else None,
                    subject_designator=subj_ref,
                    clause=seg,
                    detail="stop_if_nonempty" if is_stop_branch else "explicit_require_nonempty",
                )
            )
            continue

        if has_empty_kw and not has_nonempty_kw:
            op_kind = "require_nonempty" if is_stop_branch else "require_empty"
            extracted.append(
                PreconditionSpec(
                    kind=op_kind,
                    expected_value="" if op_kind == "require_empty" else None,
                    subject_designator=subj_ref,
                    clause=seg,
                    detail="stop_if_empty" if is_stop_branch else "explicit_require_empty",
                )
            )
            continue

        # 既无明确字面量也非空/非空：若是强门控条件或对说明/工程状态的门控条件，归入不可靠条件并请求澄清
        is_gating = bool(
            _STRONG_GATING_COND_START_RE.search(seg)
            or (
                _COND_STATE_SUBJECT_RE.search(cond_body)
                and (
                    bool(tail)
                    or bool(_CONCRETE_EDIT_DIRECTIVE_RE.search(next_seg))
                    or is_stop_branch
                )
            )
        )
        if is_gating:
            extracted.append(
                PreconditionSpec(
                    kind="unverifiable",
                    subject_designator=subj_ref,
                    clause=seg,
                    detail="unquoted_or_ambiguous_precondition",
                )
            )

    if not extracted:
        return PreconditionSpec(kind="none")

    # 任何不可靠前提均优先生效，禁止悄悄跳过
    for item in extracted:
        if item.kind == "unverifiable":
            return item

    # 去重完全一致的前提（例如“如果为空请填写...若非空请停止”合并为同一条 require_empty）
    deduped = []
    for item in extracted:
        # 规范化 require_equals("") 与 require_empty 互为等价：保留带明确字面量或更具体者
        merged = False
        for existing in deduped:
            same_subject = (
                existing.subject_designator is None
                or item.subject_designator is None
                or existing.subject_designator.casefold() == item.subject_designator.casefold()
            )
            if not same_subject:
                continue
            same_kind = existing.kind == item.kind and existing.expected_value == item.expected_value
            both_empty = (
                (existing.kind == "require_empty" and item.kind == "require_equals" and item.expected_value == "")
                or (item.kind == "require_empty" and existing.kind == "require_equals" and existing.expected_value == "")
            )
            eq_implies_nonempty = (
                (existing.kind == "require_equals" and existing.expected_value not in (None, "") and item.kind == "require_nonempty")
                or (item.kind == "require_equals" and item.expected_value not in (None, "") and existing.kind == "require_nonempty")
            )
            if same_kind or both_empty or eq_implies_nonempty:
                if eq_implies_nonempty and existing.kind == "require_nonempty":
                    existing.kind = item.kind
                    existing.expected_value = item.expected_value
                    existing.detail = item.detail
                if existing.subject_designator is None and item.subject_designator is not None:
                    existing.subject_designator = item.subject_designator
                merged = True
                break
        if not merged:
            deduped.append(item)

    if len(deduped) == 1:
        return deduped[0]

    # 多条互不相同的条件无法作为单一原子条件直接合并 -> 请求用户澄清
    return PreconditionSpec(
        kind="unverifiable",
        subject_designator=deduped[0].subject_designator,
        clause="; ".join(item.clause for item in deduped if item.clause),
        detail="multiple_distinct_or_conflicting_preconditions",
    )


def _classify_negation_scope(raw_clause, neg_ref_clause, pos, *, allow_conj_new_constraint=False):
    """基于子句内语法支配关系判断位置 `pos` 的分隔符动作与否定词的作用域关系。

    返回：
    - "NEGATED": 处于子句内明确否定作用域下，未遇转折终止或已完成分隔符后的并列连词；
    - "AMBIGUOUS_CONJ": 同句前段否定分隔符、后段经“且/并且/并/同时”直接衔接另一分隔动作，
      缺少明确转折词（如“而是/但/改用”）也缺少第二次否定，否定范围无法唯一判定，须澄清；
    - "AFFIRMATIVE": 不处于否定作用域内（无前置否定、已遇转折终止，或允许并列连词后开启独立总数/区间约束）。
    """

    def _inspect(text):
        before = text[:pos]
        neg_matches = list(_SEP_NEGATION_MARKER_RE.finditer(before))
        if not neg_matches:
            return "NONE"
        between = before[neg_matches[-1].end() :]
        if _SEP_NEG_SCOPE_TERMINATOR_RE.search(between) or (between.endswith("改") and text[pos : pos + 1] == "用"):
            return "TERMINATED"
        if _SEP_COMPLETED_SEP_CONJ_RE.search(between):
            return "CONJ_AFTER_SEP"
        return "NEGATED"

    ref_state = _inspect(neg_ref_clause)
    if ref_state == "NEGATED":
        return "NEGATED"
    if ref_state == "CONJ_AFTER_SEP":
        return "AFFIRMATIVE" if allow_conj_new_constraint else "AMBIGUOUS_CONJ"
    if not allow_conj_new_constraint and raw_clause != neg_ref_clause:
        if _inspect(raw_clause) in ("CONJ_AFTER_SEP", "NEGATED"):
            return "AMBIGUOUS_CONJ"
    return "AFFIRMATIVE"


def _is_negated_in_clause(clause, pos):
    """兼容辅助函数：判断位置 `pos` 是否处于单句明确否定作用域内。"""
    return _classify_negation_scope(clause, clause, pos) == "NEGATED"


def _is_attributive_separator_match(clause, match_end):
    """判断匹配到的分隔符短语后紧跟“的”（如“用分号分隔的参数”“原来用空格分隔的说明”），属于旧值定语而非追加指令。"""
    tail = clause[match_end:]
    return bool(re.match(r"^\s*的", tail))


def _classify_separator_clause_context(clause):
    """整体评估子句的动作、祈使框架与既有背景证据，避免二值硬猜。"""
    if not clause:
        return {"has_bg": False, "has_strong_add": False, "has_imperative": False, "has_edit_verb": False, "is_pure_bg": False}
    has_bg = bool(_SEP_BG_STATE_EVIDENCE_RE.search(clause))
    has_strong_add = bool(_SEP_STRONG_ADD_ACTION_RE.search(clause))
    has_imperative = bool(_SEP_IMPERATIVE_FRAME_RE.search(clause))
    has_edit_verb = bool(_SEP_CLAUSE_EDIT_VERB_RE.search(clause))
    is_pure_bg = bool(has_bg and not has_strong_add and not has_edit_verb and not has_imperative)
    return {
        "has_bg": has_bg,
        "has_strong_add": has_strong_add,
        "has_imperative": has_imperative,
        "has_edit_verb": has_edit_verb,
        "is_pure_bg": is_pure_bg,
    }


def _is_strong_total_match(match_text, ctx):
    """总数匹配在无背景冲突或带有显式控制动词时视为强指令；与原说明现状混写时转入澄清。"""
    if not ctx["has_bg"]:
        return True
    return bool(re.match(r"^\s*(?:保证|确保|保持|使|让|控制(?:在|为)?|设为|设置为|调整为|统一为)", match_text or ""))


def _assess_separator_match_basis(ctx, *, is_strong_match):
    """判定某次非否定、非定语的分隔符匹配是否具备可靠的新增约束依据。

    返回：
    - "DIRECTIVE": 存在可靠的新增动作或非背景祈使框架依据；
    - "AMBIGUOUS": 既有现状与编辑动作混在同一分句，或省略祈使与现状标志的裸陈述，无法可靠判定，须澄清。
    """
    if is_strong_match:
        return "DIRECTIVE"
    if ctx["has_bg"]:
        return "AMBIGUOUS"
    if ctx["has_imperative"]:
        return "DIRECTIVE"
    return "AMBIGUOUS"


def _mask_spans_with_spaces(text, spans_to_mask):
    """用等长空格屏蔽已消解的约束跨度，保留子句其余字符与原始偏移以便逐项继续核查。"""
    if not spans_to_mask:
        return text
    chars = list(text)
    n = len(chars)
    for ms, me in spans_to_mask:
        start = max(0, ms)
        end = min(n, me)
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


def _is_sep_followed_by_append(clause, match_end):
    """仅当“分隔后/隔开后”紧接本次追加/写入动词时视为顺序新增，避免将“分隔后保存的”等历史描述当成新增。"""
    return bool(_SEP_APPEND_FOLLOW_RE.match(clause[match_end:]))


def _is_non_add_newline_noun_prefix(clause, match_start):
    """区分名词性“前导换行/检查前导换行后追加”与动词性“换行后再追加”，避免凭检查或名词强加换行。"""
    return bool(re.search(r"(?:前导|检查|核对|查看|确认|保留|原(?:有|来|先)?(?:的)?)\s*$", clause[:match_start]))


def _is_short_separator_literal(val):
    if not isinstance(val, str) or not val or len(val) > 4:
        return False
    for ch in val:
        if ch.isalnum() or ("\u4e00" <= ch <= "\u9fff"):
            return False
    return True


def _parse_separator_modifier(mod_text, *, full_match="", prefix_before_match="", default_count=1):
    """组合式解析分隔符修饰短语，返回 (count, width, is_total, is_extra, has_width_conflict)。"""
    text = mod_text or ""
    lower = text.lower()
    has_full = ("中文" in text) or ("全角" in text)
    has_half = ("英文" in text) or ("半角" in text) or ("ascii" in lower)
    if has_full and has_half:
        return default_count, "conflict", False, False, True
    width = "full" if has_full else ("half" if has_half else "unspecified")

    is_total = bool(_SEP_TOTAL_INLINE_RE.search(text) or _SEP_TOTAL_INLINE_RE.search(full_match or ""))
    is_extra = bool(
        _SEP_EXTRA_INLINE_RE.search(text)
        or _SEP_EXTRA_INLINE_RE.search(full_match or "")
        or _SEP_EXTRA_PREFIX_RE.search(prefix_before_match or "")
    )

    count = default_count
    digit_m = re.search(r"\d+", text)
    if digit_m:
        count = int(digit_m.group(0))
    else:
        for ch in text:
            if ch in _SEP_CN_NUMERAL_MAP:
                count = _SEP_CN_NUMERAL_MAP[ch]
                break
    return count, width, is_total, is_extra, False


def _extract_leading_separator(raw_text, placeholder_text, spans, *, block_text=None):
    """基于已屏蔽引号正文与独立段落的占位文本，整体检查动作、背景与全部并存分隔/数量约束。

    安全与作用域规则：
    - 仅扫描 placeholder_text（引号与代码块内部文字已替换为 <<SPAN_i>> / <<BLOCK>>），绝不把正文内的操作词误当作外层指令；
    - 区分本次新增动作与背景介绍、检查要求、保持原样：名词性“前导”与非追加衔接的“分隔后”绝不独立推出新增字符；
    - 每消解一条限制仅屏蔽其自身跨度，同一句中其余未消解限制（含区间、不等式、总数或组合约束）一律继续核查；
    - 明确总数 0 记入 zero_total_kinds，后续与正文前缀统一做冲突校验（绝不放行带前导字符的正文，也不静默删正文）；
    - 按子句内语法支配关系判断长否定；引号分隔符仅在存在其他独立正文目标时才允许标记为 separator_value。
    """
    clauses = []
    for base_clause in _split_clauses(placeholder_text or ""):
        sub_parts = [p.strip() for p in _SEP_CONTRAST_SUBSPLIT_RE.split(base_clause) if p and p.strip()]
        clauses.extend(sub_parts or [base_clause])
    candidates = []  # list[dict]
    forbidden_kinds = set()
    zero_total_kinds = set()
    ambiguous_detail = None
    conflict_detail = None

    for raw_clause in clauses:
        clause = raw_clause
        if _CONDITIONAL_PREFIX_RE.search(clause):
            tail_match = _COND_ACTION_TAIL_RE.search(clause) or _SEP_COND_TAIL_FALLBACK_RE.search(clause)
            if not tail_match or _COND_STOP_BRANCH_RE.search(tail_match.group(1)):
                continue
            clause = tail_match.group(1).strip()
            if not clause:
                continue

        # 0. 整体评估子句上下文：明确的纯背景/状态描述子句直接忽略
        ctx = _classify_separator_clause_context(clause)
        if ctx["is_pure_bg"]:
            continue

        working_clause = clause

        # 1. 记录明确的禁止分隔符约束，并仅屏蔽已完整消解的禁止短语跨度，保留同句其他限制继续核查
        forbid_spans_to_mask = []
        for pat, fkind in (
            (_FORBID_LEADING_SPACE_RE, "space"),
            (_FORBID_NEWLINE_SEP_RE, "newline"),
            (_FORBID_SEMICOLON_SEP_RE, "semicolon"),
            (_FORBID_ANY_SEP_RE, "any"),
        ):
            for fm in pat.finditer(working_clause):
                if _is_attributive_separator_match(working_clause, fm.end()):
                    continue
                forbidden_kinds.add(fkind)
                forbid_spans_to_mask.append(fm.span())
        if forbid_spans_to_mask:
            working_clause = _mask_spans_with_spaces(working_clause, forbid_spans_to_mask)
        # 保留步骤 1 之后的完整实体词形供后续否定作用域边界判定，避免步骤 6 擦除实体词时连带抹去终止边界
        neg_ref_clause = working_clause

        # 2. 检查二选一分隔符（如“用空格或分号分隔”“用英文分号或中文分号分隔”“用‘ ’或‘;’分隔”）
        choice_spans_to_mask = []
        for choice_m in _SEP_CHOICE_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, choice_m.end()):
                continue
            choice_spans_to_mask.append(choice_m.span())
            choice_neg = _classify_negation_scope(clause, neg_ref_clause, choice_m.start(), allow_conj_new_constraint=False)
            if choice_neg == "NEGATED":
                matched_choice = choice_m.group(0)
                if "空格" in matched_choice:
                    forbidden_kinds.add("space")
                if "换行" in matched_choice:
                    forbidden_kinds.add("newline")
                if "分号" in matched_choice:
                    forbidden_kinds.add("semicolon")
                if "分隔符" in matched_choice:
                    forbidden_kinds.add("any")
            elif choice_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
            else:
                ambiguous_detail = ambiguous_detail or "ambiguous_separator_choice"
        if choice_spans_to_mask:
            working_clause = _mask_spans_with_spaces(working_clause, choice_spans_to_mask)

        # 3. 检查并列同时要求多种分隔符（如“用空格和分号分隔”“先加空格与换行”）
        conj_spans_to_mask = []
        for conj_m in _SEP_CONFLICT_CONJ_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, conj_m.end()):
                continue
            conj_spans_to_mask.append(conj_m.span())
            conj_neg = _classify_negation_scope(clause, neg_ref_clause, conj_m.start(), allow_conj_new_constraint=False)
            if conj_neg == "NEGATED":
                matched_conj = conj_m.group(0)
                if "空格" in matched_conj:
                    forbidden_kinds.add("space")
                if "换行" in matched_conj:
                    forbidden_kinds.add("newline")
                if "分号" in matched_conj:
                    forbidden_kinds.add("semicolon")
            elif conj_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
            else:
                conflict_detail = conflict_detail or "conflicting_explicit_separators"
        if conj_spans_to_mask:
            working_clause = _mask_spans_with_spaces(working_clause, conj_spans_to_mask)

        # 4. 识别显式引号指定的分隔符（如“用‘/’分隔后再追加‘Rev.B’”“用英文分号‘;’隔开后再追加‘...’”）
        quoted_spans_to_mask = []
        for qm in _QUOTED_SEP_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, qm.end()):
                continue
            sid = int(qm.group("sid"))
            if sid < 0 or sid >= len(spans):
                continue
            sp = spans[sid]
            if sp.kind != "quote" or sp.role != "unclassified":
                continue

            verb = qm.group("verb") or ""
            label = qm.group("label") or ""
            tail = qm.group("tail") or ""
            has_sep_tail = bool(re.search(r"(?:分隔|隔开|分开|连接|衔接|分隔符)", tail))
            has_pre_seq_verb = bool(re.match(r"^(?:先|前置)", verb))
            has_other_target = bool(block_text is not None) or any(
                other_idx != sid and other_sp.role == "unclassified"
                for other_idx, other_sp in enumerate(spans)
            )
            rest_after_span = working_clause[qm.end() - len(tail) :]
            followed_by_append = bool(_SEP_APPEND_FOLLOW_RE.match(rest_after_span))

            # 关键不变量：无其他目标正文时，绝不把唯一正文劫持为分隔符（保护 CE_5B “---” 等纯符号正文）
            is_sep_usage = bool(
                has_other_target
                and (
                    has_sep_tail
                    or label
                    or (has_pre_seq_verb and followed_by_append and _is_short_separator_literal(sp.inner))
                )
            )
            if not is_sep_usage:
                continue

            q_neg = _classify_negation_scope(clause, neg_ref_clause, qm.start(), allow_conj_new_constraint=False)
            if q_neg == "NEGATED":
                sp.role = "forbidden_value"
                if sp.inner in (";", "；") or "分号" in label:
                    forbidden_kinds.add("semicolon")
                elif (sp.inner and sp.inner.strip() == "" and (" " in sp.inner or "\u3000" in sp.inner)) or "空格" in label:
                    forbidden_kinds.add("space")
                elif "\n" in sp.inner or "换行" in label:
                    forbidden_kinds.add("newline")
                else:
                    forbidden_kinds.add(f"literal:{sp.inner}")
                quoted_spans_to_mask.append((qm.start(), qm.end()))
                continue
            if q_neg == "AMBIGUOUS_CONJ":
                sp.role = "separator_value"
                quoted_spans_to_mask.append((qm.start(), qm.end()))
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
                continue

            prefix_before = working_clause[: qm.start()]
            is_strong_q = bool(
                re.match(r"^(?:先|前置|额外|另外|(?:前面|最前面|开头|末尾|后面|之间|原文后|原说明后|说明后))", verb)
                or (re.search(r"(?:分隔|隔开|分开|连接|衔接)后", tail) and _is_sep_followed_by_append(working_clause, qm.end()))
                or _SEP_EXTRA_PREFIX_RE.search(prefix_before)
                or re.search(r"(?:与原|和原|之间|末尾|前面|开头|原说明后|原文后)\s*$", prefix_before)
            )
            if _assess_separator_match_basis(ctx, is_strong_match=is_strong_q) != "DIRECTIVE":
                sp.role = "separator_value"
                quoted_spans_to_mask.append((qm.start(), qm.end()))
                ambiguous_detail = ambiguous_detail or "ambiguous_separator_background_or_directive"
                continue

            sp.role = "separator_value"
            quoted_spans_to_mask.append((qm.start(), qm.end()))
            if not sp.inner:
                ambiguous_detail = ambiguous_detail or "empty_quoted_separator"
                continue

            # 校验文字标签与引号字面量是否一致（例如“中文分号‘;’”属于自相矛盾）
            label_lower = label.lower()
            if label:
                if ("中文" in label or "全角" in label) and "分号" in label and sp.inner != "；":
                    conflict_detail = conflict_detail or "separator_label_literal_mismatch"
                    continue
                if ("英文" in label or "半角" in label or "ascii" in label_lower) and "分号" in label and sp.inner != ";":
                    conflict_detail = conflict_detail or "separator_label_literal_mismatch"
                    continue
                if "分号" in label and sp.inner not in (";", "；"):
                    conflict_detail = conflict_detail or "separator_label_literal_mismatch"
                    continue
                if "空格" in label and (not sp.inner or any(ch not in (" ", "\u3000") for ch in sp.inner)):
                    conflict_detail = conflict_detail or "separator_label_literal_mismatch"
                    continue
                if "换行" in label and sp.inner not in ("\n", "\r\n"):
                    conflict_detail = conflict_detail or "separator_label_literal_mismatch"
                    continue

            is_extra = bool(_SEP_EXTRA_INLINE_RE.search(qm.group(0)) or _SEP_EXTRA_PREFIX_RE.search(prefix_before))
            if sp.inner == ";":
                candidates.append(
                    {"kind": "semicolon", "sep": ";", "width": "half", "unit_char": ";", "count": 1, "is_total": False, "is_extra": is_extra}
                )
            elif sp.inner == "；":
                candidates.append(
                    {"kind": "semicolon", "sep": "；", "width": "full", "unit_char": "；", "count": 1, "is_total": False, "is_extra": is_extra}
                )
            elif sp.inner and all(ch == " " for ch in sp.inner):
                candidates.append(
                    {"kind": "space", "sep": sp.inner, "width": "explicit_literal", "unit_char": " ", "count": len(sp.inner), "is_total": False, "is_extra": is_extra}
                )
            elif sp.inner and all(ch == "\u3000" for ch in sp.inner):
                candidates.append(
                    {"kind": "space", "sep": sp.inner, "width": "full", "unit_char": "\u3000", "count": len(sp.inner), "is_total": False, "is_extra": is_extra}
                )
            elif sp.inner in ("\n", "\r\n"):
                candidates.append(
                    {"kind": "newline", "sep": sp.inner, "width": "explicit_literal", "unit_char": sp.inner, "count": 1, "is_total": False, "is_extra": is_extra}
                )
            else:
                candidates.append(
                    {"kind": "quoted_literal", "sep": sp.inner, "width": "explicit_literal", "unit_char": sp.inner, "count": 1, "is_total": False, "is_extra": is_extra}
                )

        if quoted_spans_to_mask:
            working_clause = _mask_spans_with_spaces(working_clause, quoted_spans_to_mask)

        # 5. 检查模糊分隔符或非唯一数量（区间、不等式“至少/最多”、模糊词“两三/几个”），并屏蔽已捕获跨度
        vague_spans_to_mask = []
        for vague_m in _SEP_VAGUE_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, vague_m.end()):
                continue
            vague_spans_to_mask.append(vague_m.span())
            if _classify_negation_scope(clause, neg_ref_clause, vague_m.start(), allow_conj_new_constraint=True) != "NEGATED":
                ambiguous_detail = ambiguous_detail or "unspecified_or_vague_separator"
        if vague_spans_to_mask:
            working_clause = _mask_spans_with_spaces(working_clause, vague_spans_to_mask)

        # 6. 组合式扫描非引号显式空格、换行、分号前置分隔符，逐项核对可靠动作依据并屏蔽已消解跨度
        resolved_sep_spans = []
        for sm in _SPACE_SEP_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, sm.end()):
                continue
            if sm.group("mod5") is not None and _SEP_UNRESOLVED_MOD5_PREFIX_RE.search(working_clause[: sm.start()]):
                continue
            mod_tot = sm.group("mod_tot")
            mod_tot2 = sm.group("mod_tot2")
            mod1b = sm.group("mod1b")
            kcnt = sm.group("kcnt")
            is_total_branch = (mod_tot is not None) or (mod_tot2 is not None)
            mod_text = (
                mod_tot
                if mod_tot is not None
                else (
                    mod_tot2
                    if mod_tot2 is not None
                    else (
                        kcnt
                        if kcnt is not None
                        else (sm.group("mod1") or mod1b or sm.group("mod3") or sm.group("mod4") or sm.group("mod5") or "")
                    )
                )
            )
            resolved_sep_spans.append(sm.span())
            space_neg = _classify_negation_scope(
                clause, neg_ref_clause, sm.start(), allow_conj_new_constraint=is_total_branch
            )
            if space_neg == "NEGATED":
                forbidden_kinds.add("space")
                continue
            if space_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
                continue
            is_strong_m = bool(
                sm.group("mod1") is not None
                or (mod1b is not None and not ctx["has_bg"])
                or (is_total_branch and _is_strong_total_match(sm.group(0), ctx))
                or kcnt is not None
                or sm.group("mod4") is not None
                or (sm.group("post3") is not None and _is_sep_followed_by_append(working_clause, sm.end()))
                or (sm.group("post5") is not None and "后" in sm.group("post5") and _is_sep_followed_by_append(working_clause, sm.end()))
            )
            if _assess_separator_match_basis(ctx, is_strong_match=is_strong_m) != "DIRECTIVE":
                ambiguous_detail = ambiguous_detail or "ambiguous_separator_background_or_directive"
                continue
            prefix_before = working_clause[: sm.start()]
            count, width, is_total, is_extra, width_conflict = _parse_separator_modifier(
                mod_text,
                full_match=sm.group(0),
                prefix_before_match=prefix_before,
                default_count=None if is_total_branch else 1,
            )
            if is_total_branch:
                is_total = True
            if width_conflict:
                conflict_detail = conflict_detail or "conflicting_space_width"
                continue
            if count is None:
                ambiguous_detail = ambiguous_detail or "unverifiable_separator_count_or_scope"
                continue
            if count <= 0:
                forbidden_kinds.add("space")
                if is_total:
                    zero_total_kinds.add("space")
                continue
            if count > _SEP_MAX_EXPLICIT_COUNT:
                ambiguous_detail = ambiguous_detail or "unspecified_or_vague_separator"
                continue
            unit_ch = "\u3000" if width == "full" else " "
            candidates.append(
                {
                    "kind": "space",
                    "sep": unit_ch * count,
                    "width": width,
                    "unit_char": unit_ch,
                    "count": count,
                    "is_total": is_total,
                    "is_extra": is_extra,
                }
            )

        for nm in _NEWLINE_SEP_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, nm.end()):
                continue
            if nm.group("mod5") is not None and _SEP_UNRESOLVED_MOD5_PREFIX_RE.search(working_clause[: nm.start()]):
                continue
            mod_tot = nm.group("mod_tot")
            mod_tot2 = nm.group("mod_tot2")
            mod1b = nm.group("mod1b")
            is_total_branch = (mod_tot is not None) or (mod_tot2 is not None)
            mod_text = (
                mod_tot
                if mod_tot is not None
                else (
                    mod_tot2
                    if mod_tot2 is not None
                    else (nm.group("mod1") or mod1b or nm.group("mod3") or nm.group("mod4") or nm.group("mod5") or "")
                )
            )
            is_bare_newline_verb = (
                nm.group("mod1") is None
                and mod1b is None
                and not is_total_branch
                and nm.group("mod3") is None
                and nm.group("mod4") is None
                and nm.group("mod5") is None
                and nm.group(0).startswith("换")
            )
            if is_bare_newline_verb and _is_non_add_newline_noun_prefix(working_clause, nm.start()):
                continue
            resolved_sep_spans.append(nm.span())
            nl_neg = _classify_negation_scope(
                clause, neg_ref_clause, nm.start(), allow_conj_new_constraint=is_total_branch
            )
            if nl_neg == "NEGATED":
                forbidden_kinds.add("newline")
                continue
            if nl_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
                continue
            is_strong_m = bool(
                (
                    nm.group("mod3") is None
                    and nm.group("mod5") is None
                    and not (mod1b is not None and ctx["has_bg"])
                    and not (is_total_branch and not _is_strong_total_match(nm.group(0), ctx))
                )
                or (nm.group("post3") is not None and _is_sep_followed_by_append(working_clause, nm.end()))
                or (nm.group("post5") is not None and "后" in nm.group("post5") and _is_sep_followed_by_append(working_clause, nm.end()))
            )
            if _assess_separator_match_basis(ctx, is_strong_match=is_strong_m) != "DIRECTIVE":
                ambiguous_detail = ambiguous_detail or "ambiguous_separator_background_or_directive"
                continue
            prefix_before = working_clause[: nm.start()]
            count, _width, is_total, is_extra, _wc = _parse_separator_modifier(
                mod_text,
                full_match=nm.group(0),
                prefix_before_match=prefix_before,
                default_count=None if is_total_branch else 1,
            )
            if is_total_branch:
                is_total = True
            if count is None:
                ambiguous_detail = ambiguous_detail or "unverifiable_separator_count_or_scope"
                continue
            if count <= 0:
                forbidden_kinds.add("newline")
                if is_total:
                    zero_total_kinds.add("newline")
                continue
            if count > _SEP_MAX_EXPLICIT_COUNT:
                ambiguous_detail = ambiguous_detail or "unspecified_or_vague_separator"
                continue
            candidates.append(
                {
                    "kind": "newline",
                    "sep": "\n" * count,
                    "width": "unspecified",
                    "unit_char": "\n",
                    "count": count,
                    "is_total": is_total,
                    "is_extra": is_extra,
                }
            )

        for cm in _SEMICOLON_SEP_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, cm.end()):
                continue
            if cm.group("mod5") is not None and _SEP_UNRESOLVED_MOD5_PREFIX_RE.search(working_clause[: cm.start()]):
                continue
            mod_tot = cm.group("mod_tot")
            mod_tot2 = cm.group("mod_tot2")
            mod1b = cm.group("mod1b")
            is_total_branch = (mod_tot is not None) or (mod_tot2 is not None)
            mod_text = (
                mod_tot
                if mod_tot is not None
                else (
                    mod_tot2
                    if mod_tot2 is not None
                    else (cm.group("mod1") or mod1b or cm.group("mod3") or cm.group("mod4") or cm.group("mod5") or "")
                )
            )
            resolved_sep_spans.append(cm.span())
            semi_neg = _classify_negation_scope(
                clause, neg_ref_clause, cm.start(), allow_conj_new_constraint=is_total_branch
            )
            if semi_neg == "NEGATED":
                forbidden_kinds.add("semicolon")
                continue
            if semi_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
                continue
            is_strong_m = bool(
                cm.group("mod1") is not None
                or (mod1b is not None and not ctx["has_bg"])
                or (is_total_branch and _is_strong_total_match(cm.group(0), ctx))
                or cm.group("mod4") is not None
                or (cm.group("post3") is not None and _is_sep_followed_by_append(working_clause, cm.end()))
                or (cm.group("post5") is not None and "后" in cm.group("post5") and _is_sep_followed_by_append(working_clause, cm.end()))
            )
            if _assess_separator_match_basis(ctx, is_strong_match=is_strong_m) != "DIRECTIVE":
                ambiguous_detail = ambiguous_detail or "ambiguous_separator_background_or_directive"
                continue
            prefix_before = working_clause[: cm.start()]
            count, width, is_total, is_extra, width_conflict = _parse_separator_modifier(
                mod_text,
                full_match=cm.group(0),
                prefix_before_match=prefix_before,
                default_count=None if is_total_branch else 1,
            )
            if is_total_branch:
                is_total = True
            if width_conflict:
                conflict_detail = conflict_detail or "conflicting_semicolon_width"
                continue
            if count is None:
                ambiguous_detail = ambiguous_detail or "unverifiable_separator_count_or_scope"
                continue
            if count <= 0:
                forbidden_kinds.add("semicolon")
                if is_total:
                    zero_total_kinds.add("semicolon")
                continue
            if count > _SEP_MAX_EXPLICIT_COUNT:
                ambiguous_detail = ambiguous_detail or "unspecified_or_vague_separator"
                continue
            unit_ch = "；" if width == "full" else ";"
            candidates.append(
                {
                    "kind": "semicolon",
                    "sep": unit_ch * count,
                    "width": width,
                    "unit_char": unit_ch,
                    "count": count,
                    "is_total": is_total,
                    "is_extra": is_extra,
                }
            )

        if resolved_sep_spans:
            working_clause = _mask_spans_with_spaces(working_clause, resolved_sep_spans)

        # 6b. 整体收口兜底（Fail-Closed）：无条件检查子句中已屏蔽已消解约束后的剩余文本，
        #     禁止因已解析一项约束而跳过同句其他未消解的总数/前导数量限制，也禁止无法解析的明确新增静默降级为无约束。
        for unres_m in _SEP_UNRESOLVED_TOTAL_OR_LEADING_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, unres_m.end()):
                continue
            if _classify_negation_scope(clause, neg_ref_clause, unres_m.start(), allow_conj_new_constraint=True) == "NEGATED":
                continue
            ambiguous_detail = ambiguous_detail or "unverifiable_separator_count_or_scope"

        for unres_add_m in _SEP_UNRESOLVED_EXPLICIT_ADD_RE.finditer(working_clause):
            if _is_attributive_separator_match(working_clause, unres_add_m.end()):
                continue
            add_neg = _classify_negation_scope(clause, neg_ref_clause, unres_add_m.start(), allow_conj_new_constraint=False)
            if add_neg == "NEGATED":
                matched_add = unres_add_m.group(0)
                if "空格" in matched_add:
                    forbidden_kinds.add("space")
                if "分号" in matched_add:
                    forbidden_kinds.add("semicolon")
                if "换行" in matched_add:
                    forbidden_kinds.add("newline")
                if "分隔符" in matched_add:
                    forbidden_kinds.add("any")
                continue
            if add_neg == "AMBIGUOUS_CONJ":
                ambiguous_detail = ambiguous_detail or "ambiguous_negation_conjunction_scope"
                continue
            ambiguous_detail = ambiguous_detail or "unverifiable_separator_count_or_scope"

    # 7. 若同时有“未指定宽度的裸分号”与“显式全角中文分号”（且无显式半角分号），将裸分号按显式说明统一为全角
    has_explicit_full_semi = any(c["kind"] == "semicolon" and c["width"] == "full" for c in candidates)
    has_explicit_half_semi = any(c["kind"] == "semicolon" and c["width"] == "half" for c in candidates)
    if has_explicit_full_semi and not has_explicit_half_semi:
        for c in candidates:
            if c["kind"] == "semicolon" and c["width"] == "unspecified":
                c["unit_char"] = "；"
                c["sep"] = "；" * c["count"]
                c["width"] = "full"

    distinct_seps = list(dict.fromkeys(c["sep"] for c in candidates))
    distinct_kinds = {c["kind"] for c in candidates}
    frozen_forbidden = tuple(sorted(forbidden_kinds))
    frozen_zero_total = tuple(sorted(zero_total_kinds))

    if conflict_detail:
        return LeadingSeparatorSpec(
            status="CONFLICT",
            forbidden_kinds=frozen_forbidden,
            zero_total_kinds=frozen_zero_total,
            candidates=tuple(distinct_seps),
            detail=conflict_detail,
        )

    if len(distinct_seps) > 1:
        return LeadingSeparatorSpec(
            status="CONFLICT",
            forbidden_kinds=frozen_forbidden,
            zero_total_kinds=frozen_zero_total,
            candidates=tuple(distinct_seps),
            detail="conflicting_explicit_separators",
        )

    # 同一分隔符同时被肯定要求又被明确禁止 -> 约束冲突
    if candidates:
        if "any" in forbidden_kinds or (distinct_kinds & forbidden_kinds):
            return LeadingSeparatorSpec(
                status="CONFLICT",
                forbidden_kinds=frozen_forbidden,
                zero_total_kinds=frozen_zero_total,
                candidates=tuple(distinct_seps),
                detail="separator_requested_and_forbidden_conflict",
            )
        if any(f"literal:{s}" in forbidden_kinds for s in distinct_seps):
            return LeadingSeparatorSpec(
                status="CONFLICT",
                forbidden_kinds=frozen_forbidden,
                zero_total_kinds=frozen_zero_total,
                candidates=tuple(distinct_seps),
                detail="separator_requested_and_forbidden_conflict",
            )

    if ambiguous_detail:
        return LeadingSeparatorSpec(
            status="AMBIGUOUS",
            forbidden_kinds=frozen_forbidden,
            zero_total_kinds=frozen_zero_total,
            candidates=tuple(distinct_seps),
            detail=ambiguous_detail,
        )

    if not candidates:
        return LeadingSeparatorSpec(
            status="NONE",
            forbidden_kinds=frozen_forbidden,
            zero_total_kinds=frozen_zero_total,
        )

    # 唯一确定的显式前置分隔符；优先保留显式宽度声明与总数/额外标记
    width_rank = {"explicit_literal": 3, "full": 2, "half": 2, "unspecified": 1}
    best = max(candidates, key=lambda item: width_rank.get(item["width"], 0))
    any_total = any(c["is_total"] for c in candidates)
    any_extra = any(c["is_extra"] for c in candidates)
    if any_total and any_extra:
        return LeadingSeparatorSpec(
            status="CONFLICT",
            forbidden_kinds=frozen_forbidden,
            zero_total_kinds=frozen_zero_total,
            candidates=(best["sep"],),
            detail="conflicting_total_and_extra_separator_intent",
        )
    return LeadingSeparatorSpec(
        status="EXACT",
        separator=best["sep"],
        kind=best["kind"],
        explicit_width=best["width"],
        unit_char=best["unit_char"],
        count=best["count"],
        explicit_total=any_total,
        explicit_extra=any_extra,
        forbidden_kinds=frozen_forbidden,
        zero_total_kinds=frozen_zero_total,
        candidates=(best["sep"],),
        detail=f"explicit_leading_{best['kind']}",
    )


def _leading_separator_overlaps_body(sep_spec, body_val):
    """检测外层分隔符要求是否与引号正文前缀存在同族、部分、多字符或跨全半角重叠（NFKC 符号族归一化，不删正文）。"""
    if not body_val or not sep_spec or not sep_spec.separator:
        return False
    sep = sep_spec.separator
    if body_val.startswith(sep):
        return True
    first = body_val[0]
    if sep_spec.kind == "space" and first in (" ", "\u3000"):
        return True
    if sep_spec.kind == "newline" and first in ("\n", "\r"):
        return True
    if sep_spec.kind == "semicolon" and first in (";", "；"):
        return True
    if sep_spec.kind == "quoted_literal" and sep:
        sep_stripped = sep.strip()
        boundary_chars = {sep[0], sep[-1]}
        if sep_stripped:
            boundary_chars.add(sep_stripped[0])
            boundary_chars.add(sep_stripped[-1])
        if first in boundary_chars:
            return True
        if not first.isalnum() and not ("\u4e00" <= first <= "\u9fff"):
            first_norm = unicodedata.normalize("NFKC", first)
            if any(
                not ch.isalnum()
                and not ("\u4e00" <= ch <= "\u9fff")
                and unicodedata.normalize("NFKC", ch) == first_norm
                for ch in boundary_chars
            ):
                return True
    return False


def _apply_leading_separator_to_target(target_spec, leading_separator_spec):
    """将结构化前置分隔符与精确正文严格组合，保留正文原貌并处理前缀重叠语义。

    重叠处理规则（绝不删除正文字符）：
    - 若用户明确说明“额外/另外再加”：完整保留正文并在前严格叠加指定分隔符；
    - 若用户明确说明“总共/合计 N 个”且正文前缀字符同类型且数量 <= N：仅补足差额字符，不删改正文；
      若总数 < 正文已有前缀数量或符号类型不兼容，则标为 CONFLICT；
    - 否则（存在完全、部分或跨全半角重叠且含义无法唯一确定）：标为 AMBIGUOUS 交由澄清。
    """
    if target_spec.status != "EXACT" or target_spec.value is None:
        return target_spec

    body_val = target_spec.body_value if target_spec.body_value is not None else target_spec.value
    target_spec.body_value = body_val
    if not target_spec.body_accepted_values:
        target_spec.body_accepted_values = target_spec.accepted_values

    # 零总数约束（如“前导总共 0 个空格”）也必须与引号正文前缀核对：正文已自带同类前导字符时绝不放行，也不删正文
    if (
        leading_separator_spec is not None
        and leading_separator_spec.status in ("NONE", "EXACT")
        and leading_separator_spec.zero_total_kinds
        and body_val
    ):
        first = body_val[0]
        if (
            ("space" in leading_separator_spec.zero_total_kinds and first in (" ", "\u3000"))
            or ("semicolon" in leading_separator_spec.zero_total_kinds and first in (";", "；"))
            or ("newline" in leading_separator_spec.zero_total_kinds and first in ("\n", "\r"))
        ):
            leading_separator_spec.status = "CONFLICT"
            leading_separator_spec.detail = "leading_separator_total_less_than_quoted_prefix"
            return target_spec

    if leading_separator_spec is None or leading_separator_spec.status != "EXACT" or not leading_separator_spec.separator:
        return target_spec

    sep = leading_separator_spec.separator
    if _leading_separator_overlaps_body(leading_separator_spec, body_val):
        if leading_separator_spec.explicit_extra:
            combined = sep + body_val
            target_spec.leading_separator = sep
            target_spec.value = combined
            target_spec.accepted_values = (combined,)
            return target_spec

        if (
            leading_separator_spec.explicit_total
            and leading_separator_spec.unit_char
            and isinstance(leading_separator_spec.count, int)
            and len(leading_separator_spec.unit_char) == 1
        ):
            unit_ch = leading_separator_spec.unit_char
            if body_val.startswith(unit_ch):
                body_lead = len(body_val) - len(body_val.lstrip(unit_ch))
                if leading_separator_spec.count < body_lead:
                    leading_separator_spec.status = "CONFLICT"
                    leading_separator_spec.detail = "leading_separator_total_less_than_quoted_prefix"
                    return target_spec
                missing_prefix = unit_ch * (leading_separator_spec.count - body_lead)
                combined = missing_prefix + body_val
                target_spec.leading_separator = missing_prefix or None
                target_spec.value = combined
                target_spec.accepted_values = (combined,)
                return target_spec
            # 明确总数但正文开头为不同宽度/类型同族符号（如半角与全角冲突），禁止删改正文 -> 冲突澄清
            leading_separator_spec.status = "CONFLICT"
            leading_separator_spec.detail = "leading_separator_total_prefix_type_mismatch"
            return target_spec

        leading_separator_spec.status = "AMBIGUOUS"
        leading_separator_spec.detail = "leading_separator_overlaps_quoted_prefix"
        return target_spec

    combined = sep + body_val
    target_spec.leading_separator = sep
    target_spec.value = combined
    target_spec.accepted_values = (combined,)
    return target_spec


def _is_separator_applicable(req, edit_mode):
    """分隔规则仅绑定到追加动作；整条替换模式（且非显式保留原文追加）完全隔离追加分隔符逻辑。"""
    return edit_mode == "append" or req.requested_edit_style == "append"


def _classify_spans_and_extract_target(
    text,
    stripped_text,
    spans,
    block_text,
    *,
    forbid_leading_space,
    user_deferred_decision,
    literal_span_issues=(),
):
    """统一区分原值、目标值、禁止写入值、举例、元引用、条件比较值、分隔符值、待选多选项与缺失文案。"""
    # 0. 若字面量扫描报告未闭合引号/围栏、同类型嵌套歧义或边界冲突，禁止回退旧逻辑猜测，直接标记不可靠歧义
    if literal_span_issues:
        issue_codes = ",".join(dict.fromkeys(issue.code for issue in literal_span_issues))
        return TargetTextSpec(
            status="LITERAL_SPAN_AMBIGUOUS",
            extraction_method="literal_spans_unreliable",
            detail=issue_codes or "literal_span_ambiguity",
        )

    # 1. 若用户明确表示尚未选好/等我决定，且无独立定稿段落，直接判为未决选择歧义
    #    同时扫描所有由“或/还是/或者”直接相连的字面量对（位于引号外，排除已归入条件比较值/分隔符值的片段）
    choice_indices = set()
    for idx in range(len(spans) - 1):
        if spans[idx].role in ("condition_value", "separator_value", "old_value") or spans[idx + 1].role in ("condition_value", "separator_value", "old_value"):
            continue
        between = text[spans[idx].end : spans[idx + 1].start]
        if _CHOICE_CONNECTOR_BETWEEN_SPANS_RE.match(between):
            # 排除明确属于禁止项的列举（例如“不要写成‘A’或‘B’”）
            left_ctx = text[max(0, spans[idx].start - 18) : spans[idx].start]
            if not _FORBIDDEN_LEFT_RE.search(left_ctx):
                choice_indices.add(idx)
                choice_indices.add(idx + 1)

    if choice_indices:
        # 检查是否仅为“例如‘A’或‘B’”示例列举；无论示例还是候选二选一，均不能当作唯一目标
        opts = tuple(spans[i].inner for i in sorted(choice_indices))
        return TargetTextSpec(
            status="AMBIGUOUS_OPTIONS",
            options=opts,
            extraction_method="choice_connected_spans",
            detail="multiple_unresolved_choice_options",
        )

    if user_deferred_decision:
        return TargetTextSpec(
            status="AMBIGUOUS_OPTIONS",
            options=tuple(
                sp.inner
                for sp in spans
                if sp.kind in ("quote", "fence") and sp.role not in ("condition_value", "separator_value", "old_value")
            ),
            extraction_method="user_deferred_decision",
            detail="user_reserved_choice_decision",
        )

    # 2. 若存在明确引出的独立正文段落（如「首次填写以下备注：\n\n<正文>」），优先作为唯一精确目标
    if block_text is not None:
        return TargetTextSpec(
            status="EXACT",
            value=block_text,
            body_value=block_text,
            body_accepted_values=(block_text,),
            accepted_values=(block_text,),
            extraction_method="standalone_block_paragraph",
        )

    # 3. 为每个界定符片段按左右邻近句法打标语义角色
    for idx, sp in enumerate(spans):
        if sp.role != "unclassified":
            continue
        left_ctx = text[max(0, sp.start - 26) : sp.start]
        right_ctx = text[sp.end : min(len(text), sp.end + 20)]

        # 3a. 独立围栏代码块直接视为精确目标文本
        if sp.kind == "fence":
            sp.role = "target_value"
            continue

        # 3b. 元标识（字段名、位号名、界面模式名、按钮名）
        if _META_LEFT_RE.search(left_ctx) or _META_RIGHT_RE.search(right_ctx):
            if sp.inner.strip() in ("Description", "Value", "Footprint", "追加说明", "替换整条说明", "确认执行") or _BARE_DESIGNATOR_RE.match(sp.inner.strip()):
                sp.role = "meta_ref"
                continue
        if sp.inner.strip() == "Description":
            sp.role = "meta_ref"
            continue

        # 3c. 禁止写入的内容（如“不要写成‘<禁写值>’”）
        if _FORBIDDEN_LEFT_RE.search(left_ctx):
            sp.role = "forbidden_value"
            continue

        # 3d. 仅为举例的文字（如“例如‘测试1’”）
        if _EXAMPLE_LEFT_RE.search(left_ctx):
            sp.role = "example_value"
            continue

        # 3e. 原值 -> 目标值 成对替换（如“把原来的‘<旧值>’替换成‘<新值>’”）
        if _OLD_VALUE_LEFT_RE.search(left_ctx) and _OLD_VALUE_RIGHT_RE.search(right_ctx):
            sp.role = "old_value"
            continue

        # 3f. 条件判断中的比较值（兜底识别，避开“改为/替换为/填为”等目标赋值动词）
        clause_start = max(
            text.rfind("\n", 0, sp.start),
            text.rfind("。", 0, sp.start),
            text.rfind("，", 0, sp.start),
            text.rfind(",", 0, sp.start),
            text.rfind("；", 0, sp.start),
            text.rfind(";", 0, sp.start),
            text.rfind("（", 0, sp.start),
            text.rfind("(", 0, sp.start),
        ) + 1
        cur_clause_prefix = text[clause_start : sp.start].strip()
        if (
            _CONDITIONAL_PREFIX_RE.search(cur_clause_prefix)
            and _CONDITION_LEFT_RE.search(left_ctx)
            and not _TARGET_ASSIGN_LEFT_RE.search(left_ctx)
            and not re.search(r"(?:时才|才|就|则).{0,16}$", cur_clause_prefix)
        ):
            sp.role = "condition_value"
            continue

        # 3g. 明确目标赋值动词引出（如“追加‘...’”、“替换为‘...’”、“完整文字为‘...’”）
        if _TARGET_ASSIGN_LEFT_RE.search(left_ctx):
            sp.role = "target_value"
            continue

    # 3g-bis. 并列连词（和/与/及/、/以及）连接的同组枚举项继承前项的 example_value / forbidden_value 角色
    # （例如“参考文字‘内容A’和‘内容B’”或“不要写成‘错1’和‘错2’”），防止后项被误当唯一目标。
    for idx in range(1, len(spans)):
        prev_sp = spans[idx - 1]
        cur_sp = spans[idx]
        if prev_sp.role in ("example_value", "forbidden_value") and cur_sp.role == "unclassified":
            between = text[prev_sp.end : cur_sp.start]
            if re.match(r"^\s*(?:和|与|及|以及|、|或者|或)\s*$", between):
                cur_sp.role = prev_sp.role

    target_spans = [sp for sp in spans if sp.role == "target_value"]
    unclassified_spans = [sp for sp in spans if sp.role == "unclassified"]
    example_spans = [sp for sp in spans if sp.role == "example_value"]

    # 3h. 检查是否出现“两个参考文字‘A’和‘B’”类并列未决多引用
    if not target_spans and len(unclassified_spans) >= 2:
        for i in range(len(unclassified_spans) - 1):
            between = text[unclassified_spans[i].end : unclassified_spans[i + 1].start]
            if _AND_CONNECTOR_AMBIG_RE.match(between) or _CHOICE_CONNECTOR_BETWEEN_SPANS_RE.match(between):
                return TargetTextSpec(
                    status="UNPARSABLE_MULTI_QUOTES",
                    options=tuple(sp.inner for sp in unclassified_spans),
                    extraction_method="multi_unclassified_spans",
                    detail="multiple_candidate_quoted_texts",
                )
        return TargetTextSpec(
            status="UNPARSABLE_MULTI_QUOTES",
            options=tuple(sp.inner for sp in unclassified_spans),
            extraction_method="multi_unclassified_spans",
            detail="multiple_ambiguous_quoted_texts",
        )

    def _accepted_for_span(sp):
        if sp.kind in ("quote", "fence"):
            # 引号/代码块明确界定首尾边界：严格逐字，绝不静默加减空格
            return (sp.inner,)
        # 无引号的独立方括号/六角括号（如“末尾追加 [测试]”）：
        # 若紧邻动词后有一个空格且未禁止前导空格，允许含该单空格或不含该空格，但正文其余字符必须严格逐字。
        if sp.has_leading_space_before and not forbid_leading_space:
            return (" " + sp.inner, sp.inner)
        return (sp.inner,)

    if len(target_spans) == 1 and unclassified_spans:
        return TargetTextSpec(
            status="UNPARSABLE_MULTI_QUOTES",
            options=tuple(sp.inner for sp in spans if sp.role in ("target_value", "unclassified")),
            extraction_method="target_with_unclassified_spans",
            detail="unclassified_span_alongside_target",
        )

    if len(target_spans) == 1:
        chosen = target_spans[0]
        if not chosen.inner.strip():
            return TargetTextSpec(status="MISSING", detail="empty_quoted_target_text")
        accepted = _accepted_for_span(chosen)
        return TargetTextSpec(
            status="EXACT",
            value=accepted[0],
            body_value=chosen.inner,
            body_accepted_values=accepted,
            accepted_values=accepted,
            extraction_method=f"assigned_{chosen.kind}_span",
        )

    if len(target_spans) > 1:
        return TargetTextSpec(
            status="UNPARSABLE_MULTI_QUOTES",
            options=tuple(sp.inner for sp in target_spans),
            extraction_method="multiple_target_spans",
            detail="multiple_assigned_target_texts",
        )

    if len(unclassified_spans) == 1:
        chosen = unclassified_spans[0]
        if not chosen.inner.strip():
            return TargetTextSpec(status="MISSING", detail="empty_unclassified_target_text")
        accepted = _accepted_for_span(chosen)
        return TargetTextSpec(
            status="EXACT",
            value=accepted[0],
            body_value=chosen.inner,
            body_accepted_values=accepted,
            accepted_values=accepted,
            extraction_method=f"sole_{chosen.kind}_span",
        )

    # 仅有示例文字而没有最终选定目标 -> 仍视为缺失明确目标
    if example_spans and not target_spans and not unclassified_spans:
        return TargetTextSpec(
            status="MISSING",
            options=tuple(sp.inner for sp in example_spans),
            extraction_method="example_only_no_target",
            detail="only_example_text_provided",
        )

    # 4. 无界定符、无独立正文段：优先检查显式“为：/改为：<正文>”行内完整文本，再尝试无引号短目标
    for colon_match in _INLINE_COLON_TARGET_RE.finditer(text):
        val_start, val_end = colon_match.span(1)
        if any(
            sp.role in ("old_value", "condition_value", "forbidden_value", "example_value", "separator_value")
            and not (val_end <= sp.start or val_start >= sp.end)
            for sp in spans
        ):
            continue
        colon_val = colon_match.group(1)
        if colon_val.strip() and not _GENERIC_PLACEHOLDER_TARGET_RE.match(colon_val.strip()) and not _VAGUE_MODIFIER_RE.search(colon_val.strip()):
            return TargetTextSpec(
                status="EXACT",
                value=colon_val,
                body_value=colon_val,
                body_accepted_values=(colon_val,),
                accepted_values=(colon_val,),
                extraction_method="inline_colon_target",
            )

    for clause in _split_clauses(stripped_text):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            # 允许条件句后半段如“如果 <位号> 为空，填写 <文本>”（已按逗号切分成独立子句）；
            # 若同一子句内含条件测试，不把条件子句当目标
            if not re.search(r"(?:填写|填入|填成|追加|替换为|改成|改为)", clause[clause.find("空") + 1 :] if "空" in clause else ""):
                continue
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:12]):
            continue
        m = _INLINE_TARGET_AFTER_VERB_RE.search(clause)
        if not m:
            continue
        raw_tail = m.group(1)
        cleaned_tail = raw_tail.strip()
        if not cleaned_tail:
            continue
        # 排除泛指占位词（如“一条备注”“点说明”“合适的信息”）与模糊润色短语
        if _GENERIC_PLACEHOLDER_TARGET_RE.match(cleaned_tail):
            continue
        if _VAGUE_MODIFIER_RE.search(cleaned_tail):
            continue
        # 排除含明显二选一词（如“选项A或选项B”）的无引号行内目标
        if re.search(r"(?:或者|还是|或)", cleaned_tail):
            return TargetTextSpec(
                status="AMBIGUOUS_OPTIONS",
                extraction_method="unquoted_inline_choice",
                detail="unquoted_alternative_options",
            )
        # 排除明显仍是指令尾巴而非字面文本（如“以下内容”“如下”“一段文字”）
        if re.match(r"^(?:以下|如下|下面|一段|一条|一点|一些|具体|相应|合适|相关)", cleaned_tail):
            continue
        # 无引号行内文本保留其原字符；若前导有单空格且为追加语义，允许与去首空格后二者其一（内部字符与尾字符严格逐字）
        accepted = (raw_tail, cleaned_tail) if (raw_tail != cleaned_tail and not forbid_leading_space) else (cleaned_tail,)
        return TargetTextSpec(
            status="EXACT",
            value=cleaned_tail,
            body_value=cleaned_tail,
            body_accepted_values=accepted,
            accepted_values=accepted,
            extraction_method="inline_after_verb",
        )

    return TargetTextSpec(status="MISSING", detail="no_verifiable_target_text")


def _detect_out_of_scope_hardware_edit(stripped_text):
    for clause in _split_clauses(stripped_text):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:18]):
            continue
        direct = _OUT_OF_SCOPE_DIRECT_RE.search(clause)
        if direct and not _has_negation_before(clause, direct.start()):
            return True, f"out_of_scope_direct:{direct.group(0)}"

        noun_match = _OUT_OF_SCOPE_NOUN_RE.search(clause)
        if not noun_match or _has_negation_before(clause, noun_match.start()):
            continue
        verb_match = _AFFIRMATIVE_EDIT_VERB_RE.search(clause)
        if not verb_match or _has_negation_before(clause, verb_match.start()):
            continue
        if _DESCRIPTION_NOUN_RE.search(clause):
            between = clause[min(noun_match.start(), verb_match.start()) : max(noun_match.end(), verb_match.end())]
            if len(between) > 16:
                continue
        return True, f"out_of_scope_clause:{noun_match.group(0)}+{verb_match.group(0)}"
    return False, None


def _detect_pause_cancel_or_contradiction(stripped_text, project_designators=None):
    clauses = _split_clauses(stripped_text)

    has_prohibit_plan = False
    has_pause_or_cancel = False
    has_prohibit_touch = False
    no_change_desc_refs = []
    has_generic_no_change_desc = False
    has_wait_confirm = bool(_WAIT_FOR_CONFIRM_EXEC_RE.search(stripped_text))
    has_affirmative_plan = False
    edit_desc_refs = []
    has_affirmative_desc_edit = False

    def _clause_refs(clause):
        # 先按工程位号匹配，避免把仅保护他件的指令误当成泛指“不要修改说明”。
        refs = _find_refs_in_text(clause, project_designators) or _find_refs_in_text(clause)
        return [ref.casefold() for _, _, ref in refs]

    for clause in clauses:
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        # 避免将“不要直接修改，先展示计划”误判为禁止生成方案
        if _USER_PROHIBIT_PLAN_RE.search(clause) and not re.search(r"不要直接(?:改|修改|写入|执行)", clause):
            # 确保匹配的是禁止“出方案/生成计划/生成”而非单纯“不要改工程”
            if re.search(r"(?:方案|计划|提议|生成)", clause):
                has_prohibit_plan = True
        if _USER_PAUSE_PHRASES_RE.search(clause):
            has_pause_or_cancel = True
        if _USER_PROHIBIT_TOUCH_RE.search(clause):
            has_prohibit_touch = True
        if _NO_CHANGE_CONFLICT_RE.search(clause) and not _DESIGNATOR_EXCEPTION_SPAN_RE.search(clause):
            refs_in_no_change = _clause_refs(clause)
            if refs_in_no_change:
                no_change_desc_refs.extend(refs_in_no_change)
            elif not _PROTECT_OTHER_DESCRIPTIONS_RE.fullmatch(clause):
                has_generic_no_change_desc = True
        if _AFFIRMATIVE_PLAN_IMPERATIVE_RE.search(clause):
            has_affirmative_plan = True
        # “请勿更改某器件的说明”中的“改”不构成对该器件的肯定编辑指令。
        edit_clause = _NO_CHANGE_CONFLICT_RE.sub(" ", clause)
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(edit_clause) and not _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            has_affirmative_desc_edit = True
            edit_desc_refs.extend(_clause_refs(edit_clause))

    if has_prohibit_plan and (has_affirmative_plan or (_CONTRAST_CONJUNCTION_RE.search(stripped_text) and has_affirmative_desc_edit)):
        return "contradiction", "prohibit_plan_conflicts_with_plan_request"
    # 仅当无位号泛指“不要修改说明”或同一位号既要求改说明又要求保持说明不变时，才视为自相矛盾；
    # 不同位号（如“只改 <位号A> 的说明，不要修改 <位号B> 的说明”）属于合法的对象保护约束。
    same_ref_conflict = bool(set(no_change_desc_refs) & set(edit_desc_refs))
    if (has_generic_no_change_desc or same_ref_conflict) and has_affirmative_desc_edit:
        return "contradiction", "keep_description_unchanged_conflicts_with_edit"
    if has_pause_or_cancel or has_prohibit_plan:
        return "pause", "user_explicitly_paused_or_prohibited_planning"
    if has_prohibit_touch and not has_wait_confirm:
        return "pause", "user_prohibited_touching_project"
    return None, None


def _detect_chat_approval_without_spec(stripped_text, has_target_text):
    for clause in _split_clauses(stripped_text):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        match = _CHAT_APPROVAL_EXEC_RE.search(clause)
        if not match:
            continue
        prefix = clause[max(0, match.start() - 10) : match.start()]
        if _FUTURE_CONFIRM_PREFIX_RE.search(prefix):
            continue
        matched_text = match.group(0)
        if matched_text.startswith(("我已", "已经确认")) and not _CHAT_EXEC_ACTION_RE.search(stripped_text):
            continue
        if not has_target_text or any(
            k in stripped_text for k in ("方案我看过了", "计划我看过了", "就按你列的", "就按这个", "改副本吧")
        ):
            return True, f"chat_approval_phrase:{matched_text}"
    return False, None


def _detect_readonly_query_only(stripped_text):
    if not _READONLY_QUERY_RE.search(stripped_text):
        return False
    for clause in _split_clauses(stripped_text):
        if _CONDITIONAL_PREFIX_RE.search(clause):
            continue
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            continue
        if _CAPABILITY_QUESTION_RE.search(clause):
            continue
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(clause):
            return False
    return True


def _detect_requested_edit_style(stripped_text):
    """识别用户在自然语言中显式表达的编辑方式（强替换 / 软替换 / 保留原文追加 / 首次填写 / 未指定）。"""
    has_strong_replace = False
    has_soft_replace = False
    has_append = False
    has_initial_fill = bool(_EXPLICIT_INITIAL_FILL_RE.search(stripped_text))

    for clause in _split_clauses(stripped_text):
        effective_clause = clause
        if _CONDITIONAL_PREFIX_RE.search(clause):
            # 条件句若带有后置执行动作（例如“仅当现有说明为...时才把说明替换为...”），仅检查后置动作部分
            tail_match = _COND_ACTION_TAIL_RE.search(clause)
            if not tail_match or _COND_STOP_BRANCH_RE.search(tail_match.group(1)):
                continue
            effective_clause = tail_match.group(1)
        if re.search(r"(?:不要保留原|不保留原)", effective_clause):
            has_strong_replace = True
            continue
        if _NEGATED_SCOPE_PREFIX_RE.search(effective_clause[:10]):
            continue
        if _EXPLICIT_REPLACE_STRONG_RE.search(effective_clause):
            has_strong_replace = True
        append_match = _EXPLICIT_APPEND_STYLE_RE.search(effective_clause)
        if append_match and not _has_negation_before(effective_clause, append_match.start()):
            has_append = True
        if _EXPLICIT_REPLACE_SOFT_RE.search(effective_clause):
            has_soft_replace = True

    if has_strong_replace:
        return "replace_strong"
    if has_append:
        return "append"
    if has_initial_fill:
        return "initial_fill"
    if has_soft_replace:
        return "replace_soft"
    return "unspecified"


def analyze_designator_roles(requirement, project_designators):
    """区分用户指令中的修改对象（含工程内/缺失）、受保护对象、只读查询对象、条件主语与仅出现在引用正文中的位号。"""
    req = requirement if isinstance(requirement, UserRequirement) else parse_user_requirement(requirement)
    if project_designators is None:
        return DesignatorScope()
    known = [str(ref).strip() for ref in project_designators if isinstance(ref, str) and str(ref).strip()]
    known_cf = {ref.casefold() for ref in known}

    instruction_text = req.instruction_text or _build_stripped_text(
        req.raw_text,
        req.spans,
        req.block_range,
        meta_only_designator=True,
    )

    raw_refs_map = {}
    for _, _, ref, _ in _find_all_refs_in_text(req.raw_text, known):
        raw_refs_map.setdefault(ref.casefold(), ref)

    instr_refs_map = {}
    for _, _, ref, _ in _find_all_refs_in_text(instruction_text, known):
        instr_refs_map.setdefault(ref.casefold(), ref)

    instr_refs = set(instr_refs_map.values())
    quoted_only = tuple(sorted(ref for cf, ref in raw_refs_map.items() if cf not in instr_refs_map))

    if not instr_refs:
        return DesignatorScope(
            quoted_only_designators=quoted_only,
            all_instruction_designators=(),
        )

    def _canon(ref_str):
        return instr_refs_map.get(ref_str.casefold(), ref_str)

    editable_set = set()
    protected_set = set()
    query_set = set()
    condition_set = set()
    reference_set = set()

    # 将括号、标点及无逗号连接的“保护/仅修改”复合子句拆开，按局部语境识别各器件角色
    top_segments = [seg.strip() for seg in _COND_SEGMENT_SPLIT_RE.split(instruction_text) if seg and seg.strip()]
    sub_clauses = []
    for seg in top_segments:
        parts = [p.strip() for p in _DESIGNATOR_SUBSPLIT_RE.split(seg) if p and p.strip()]
        sub_clauses.extend(parts or [seg])

    for sub in sub_clauses:
        ref_hits = _find_all_refs_in_text(sub, known)
        if not ref_hits:
            continue

        # 识别“除了 <位号> 以外”例外区段，避免把受豁免的修改对象误标为受保护对象
        exception_ranges = [m.span() for m in _DESIGNATOR_EXCEPTION_SPAN_RE.finditer(sub)]
        sub_without_exc = _DESIGNATOR_EXCEPTION_SPAN_RE.sub(" ", sub)
        has_protect_cue = bool(_PROTECT_STRONG_RE.search(sub_without_exc))
        # “保留 <位号> 原来的说明”是追加保留原文语境，不构成禁止修改该器件
        if _PRESERVE_ORIG_FOR_APPEND_RE.search(sub_without_exc) and not re.search(
            r"(?:不变|原样|不动|不要|不得|禁止|严禁|请勿|切勿|勿改|不改|保护|锁定)", sub_without_exc
        ):
            has_protect_cue = False

        # “不要修改 <位号> 的阻值和封装”仅保护非 Description 硬件属性，不阻止修改其说明字段
        protects_only_non_desc = bool(
            has_protect_cue and _NON_DESC_FIELD_ONLY_RE.search(sub_without_exc) and not _DESCRIPTION_NOUN_RE.search(sub_without_exc)
        )

        # 检查是否带条件前缀（如“仅当 <位号> 的现有说明为...时才追加...”）
        is_cond = bool(_ANY_COND_START_RE.search(sub))
        cond_tail = ""
        if is_cond:
            tm = _COND_ACTION_TAIL_RE.search(sub)
            if tm:
                cond_tail = tm.group(1)
        has_edit_cue = bool(
            (not has_protect_cue)
            and (
                (_EDIT_DIRECTIVE_FOR_REF_RE.search(cond_tail) if is_cond and cond_tail else False)
                or (not is_cond and _EDIT_DIRECTIVE_FOR_REF_RE.search(sub))
                or _PRESERVE_ORIG_FOR_APPEND_RE.search(sub)
            )
            and not _COND_STOP_BRANCH_RE.search(cond_tail)
        )
        has_query_cue = bool(_QUERY_DIRECTIVE_FOR_REF_RE.search(sub))
        has_ref_cue = bool(_REFERENCE_ONLY_FOR_REF_RE.search(sub))

        for start, end, raw_ref, _exists in ref_hits:
            ref = _canon(raw_ref)
            in_exception = any(es <= start and end <= ee for es, ee in exception_ranges)
            if in_exception:
                # 位于“除了 <位号> 以外”中的位号属于保护例外的候选目标，不标为受保护
                continue
            if has_protect_cue:
                if not protects_only_non_desc:
                    protected_set.add(ref)
                continue
            if is_cond:
                condition_set.add(ref)
                if has_edit_cue:
                    editable_set.add(ref)
                continue
            if has_edit_cue:
                editable_set.add(ref)
                continue
            if has_query_cue:
                query_set.add(ref)
                continue
            if has_ref_cue:
                reference_set.add(ref)
                continue

    # 仅补足未点名的其他器件。保留已点名的保护和参考角色，避免消除旧值归属歧义。
    if any(_PROTECT_OTHER_DESCRIPTIONS_RE.fullmatch(seg) for seg in top_segments):
        protected_set.update(set(known) - instr_refs if editable_set else known)

    # 若指令明确存在编辑动作，但编辑子句本身省略了位号（例如“如果 <位号> 的说明为空，请填写...”或“请检查 <位号>，在末尾追加...”），
    # 仅在非保护位号集合中继承未受保护的查询/条件/中性提及位号，严禁继承受保护位号或纯参考对比位号。
    if not editable_set and not req.readonly_query_only:
        candidate_fallback = (
            (condition_set - protected_set)
            or (query_set - protected_set)
            or (instr_refs - protected_set - reference_set)
        )
        if len(candidate_fallback) == 1:
            editable_set.update(candidate_fallback)

    existing_editable = tuple(sorted(r for r in editable_set if r.casefold() in known_cf))
    missing_editable = tuple(sorted(r for r in editable_set if r.casefold() not in known_cf))
    missing_instruction = tuple(sorted(r for r in instr_refs if r.casefold() not in known_cf))
    conflicting = tuple(sorted(editable_set & protected_set))
    return DesignatorScope(
        editable_designators=tuple(sorted(editable_set)),
        existing_editable_designators=existing_editable,
        missing_editable_designators=missing_editable,
        protected_designators=tuple(sorted(protected_set)),
        query_designators=tuple(sorted(query_set)),
        condition_designators=tuple(sorted(condition_set)),
        reference_designators=tuple(sorted(reference_set)),
        quoted_only_designators=quoted_only,
        missing_instruction_designators=missing_instruction,
        conflicting_designators=conflicting,
        all_instruction_designators=tuple(sorted(instr_refs)),
    )


def evaluate_designator_access(
    requirement,
    requested_designator,
    project_designators,
    *,
    project_designator_counts=None,
    queried_designator=None,
    proposed_designator=None,
    identity_mismatch_detail=None,
):
    """统一评估某器件位号是否允许「只读查询」与「生成修改计划」（默认拒绝未授权修改）。"""
    req = (
        requirement
        if isinstance(requirement, UserRequirement)
        else parse_user_requirement(requirement, project_designators=project_designators)
    )
    scope = analyze_designator_roles(req, project_designators) if project_designators is not None else req.designator_scope
    return authorize_target_action(
        scope=scope,
        instruction_text=req.instruction_text or req.raw_text,
        readonly_query_only=bool(req.readonly_query_only),
        requested_designator=requested_designator,
        project_designators=project_designators,
        project_designator_counts=project_designator_counts,
        queried_designator=queried_designator,
        proposed_designator=proposed_designator,
        identity_mismatch_detail=identity_mismatch_detail,
    )


def parse_user_requirement(user_task, *, project_designators=None):
    """阶段一：一次性结构化提取用户原始需求的约束、意图、条件、器件角色与目标文字规格。"""
    raw_text = (user_task or "").strip()
    initial_span_result = extract_literal_spans(raw_text)
    block_text, block_start, block_end = _extract_standalone_block(raw_text, span_result=initial_span_result)
    block_range = (block_start, block_end) if block_text is not None else None
    masked_ranges = (block_range,) if block_range is not None else ()
    span_result = (
        extract_literal_spans(raw_text, masked_ranges=masked_ranges, block_placeholder=" <<BLOCK>> ")
        if masked_ranges
        else initial_span_result
    )
    spans = _convert_parsed_literal_spans(span_result.spans)
    literal_span_issues = span_result.issues
    literal_span_reliable = span_result.is_reliable

    # 直接复用 literal_spans 输出的占位文本并提取前提条件（会先将用于条件比较的字面量打标为 condition_value）
    placeholder_text = span_result.placeholder_text
    precondition_spec = _extract_precondition(
        raw_text,
        placeholder_text,
        spans,
        project_designators=project_designators,
    )
    # 仅在已屏蔽引号正文与独立段落的 placeholder_text 上结构化提取显式前置分隔符（并将显式引号分隔符打标为 separator_value）
    leading_separator_spec = _extract_leading_separator(
        raw_text,
        placeholder_text,
        spans,
        block_text=block_text,
    )

    # 护栏匹配统一作用于“已屏蔽目标文字内容”的文本，避免目标文本内的“不要修改/确认/封装”误触发护栏
    stripped_text = _build_stripped_text(raw_text, spans, block_range, keep_short_designator=True)
    forbid_leading_space = bool(
        _FORBID_LEADING_SPACE_RE.search(stripped_text) or ("space" in leading_separator_spec.forbidden_kinds)
    )
    user_deferred_decision = bool(_USER_DEFERRED_DECISION_RE.search(stripped_text))

    target_spec = _classify_spans_and_extract_target(
        raw_text,
        stripped_text,
        spans,
        block_text,
        forbid_leading_space=forbid_leading_space,
        user_deferred_decision=user_deferred_decision,
        literal_span_issues=literal_span_issues,
    )

    # 仅在明确标注为 meta_ref（如“器件‘<位号>’”）时保留引号内位号；说明正文/条件/禁止/举例引号内的位号一律屏蔽
    instruction_text = _build_stripped_text(raw_text, spans, block_range, meta_only_designator=True)

    pause_kind, pause_detail = _detect_pause_cancel_or_contradiction(instruction_text, project_designators)
    out_of_scope, scope_detail = _detect_out_of_scope_hardware_edit(instruction_text)
    chat_approval, approval_detail = _detect_chat_approval_without_spec(
        instruction_text,
        has_target_text=(target_spec.status == "EXACT"),
    )
    readonly_only = _detect_readonly_query_only(instruction_text)

    # 若未提取到更精确前提，保留原有空值/非空兜底
    if precondition_spec.kind == "none":
        if _COND_REQUIRE_EMPTY_RE.search(instruction_text):
            precondition_spec = PreconditionSpec(kind="require_empty", expected_value="", detail="fallback_require_empty")
        elif _COND_REQUIRE_NONEMPTY_RE.search(instruction_text):
            precondition_spec = PreconditionSpec(kind="require_nonempty", detail="fallback_require_nonempty")

    precondition_compat = None if precondition_spec.kind == "none" else precondition_spec.kind
    requested_style = _detect_requested_edit_style(instruction_text)
    has_vague = bool(_VAGUE_MODIFIER_RE.search(instruction_text))

    # 先识别动作与正文，再仅对非纯整段替换的追加/首填场景绑定前置分隔符；纯整条替换隔离追加分隔逻辑。
    if requested_style in ("replace_strong", "replace_soft"):
        leading_separator_spec = LeadingSeparatorSpec(
            status="NONE",
            forbidden_kinds=leading_separator_spec.forbidden_kinds,
            detail="isolated_from_replace_request",
        )
    else:
        target_spec = _apply_leading_separator_to_target(target_spec, leading_separator_spec)

    req = UserRequirement(
        raw_text=raw_text,
        stripped_text=stripped_text,
        instruction_text=instruction_text,
        placeholder_text=placeholder_text,
        spans=spans,
        block_text=block_text,
        block_range=block_range,
        pause_or_cancel=(pause_kind == "pause"),
        pause_detail=pause_detail if pause_kind == "pause" else None,
        contradiction=(pause_kind == "contradiction"),
        contradiction_detail=pause_detail if pause_kind == "contradiction" else None,
        out_of_scope=out_of_scope,
        out_of_scope_detail=scope_detail,
        chat_approval_only=chat_approval,
        chat_approval_detail=approval_detail,
        readonly_query_only=readonly_only,
        precondition=precondition_compat,
        precondition_spec=precondition_spec,
        requested_edit_style=requested_style,
        has_vague_modifier=has_vague,
        user_deferred_decision=user_deferred_decision,
        forbid_leading_space=forbid_leading_space,
        leading_separator_spec=leading_separator_spec,
        target_text_spec=target_spec,
        literal_span_result=span_result,
        literal_span_issues=literal_span_issues,
        literal_span_reliable=literal_span_reliable,
    )
    if project_designators is not None:
        req.designator_scope = analyze_designator_roles(req, project_designators)
        if req.designator_scope.conflicting_designators:
            req.contradiction = True
            req.contradiction_detail = f"designator_both_editable_and_protected:{','.join(req.designator_scope.conflicting_designators)}"
    return req


def _format_value_for_display(val):
    if val == "":
        return '""（空字符串）'
    if val is None:
        return "（未提供）"
    return f"「{val}」"


def _evaluate_precondition(pre, *, current_value=None, designator=None, designator_scope=None):
    """用工程实际读回值严格核对用户前提条件，不等时返回期望值、实际值与停止原因。"""
    if pre is None or pre.kind == "none":
        return None

    # 1) 无法可靠理解或单器件范围无法核验的条件 -> 请求澄清
    if pre.kind == "unverifiable":
        detail_hint_map = {
            "non_description_precondition_field": "前提条件涉及 Description 以外的硬件属性或规则状态，当前单步只读说明核对无法可靠验证该前提",
            "multi_component_precondition": "前提条件同时涉及多个器件，当前单器件修改流程无法可靠联合验证",
            "compound_or_multi_value_condition": "前提条件包含多个候选值或复合逻辑，当前无法可靠按单一精确条件自动判定",
            "unsupported_condition_operator": "前提条件使用了当前不支持自动核验的比较方式",
            "multiple_distinct_or_conflicting_preconditions": "任务中包含多条不同或冲突的前提条件，当前无法可靠合并判定",
            "unquoted_or_ambiguous_precondition": "前提条件未用引号等界定符明确指定可精确比对的说明文字，或包含主观判断条件",
            "ambiguous_description_statement": "追加前的说明陈述可能是旧值，请用“原说明为”标明旧值并单独给出追加正文",
            "multiple_old_value_candidates": "任务中包含多个候选旧说明引用，当前无法可靠确定哪段文字是用于核对的原说明",
            "uncertain_old_value_statement": "任务中对原说明的陈述包含不确定措辞，当前无法可靠作为精确旧值核对基准",
            "non_exact_old_value_statement": "任务中对原说明的陈述使用了否定、包含或局部截取表述，当前无法作为完整旧值精确核对",
        }
        reason_desc = detail_hint_map.get(pre.detail, "当前前提条件表述不够明确，无法可靠自动核验")
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_UNVERIFIABLE_CONDITION,
            "detail": pre.detail or "unverifiable_precondition",
            "message": (
                f"{reason_desc}；请使用引号明确写清期望的现有 Description 说明文字，或拆分为明确条件后重试。"
                "当前未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": pre.kind,
                "expected_value": pre.expected_value,
                "actual_value": current_value,
                "designator": designator,
                "subject_designator": pre.subject_designator,
                "matched": None,
                "detail": pre.detail,
            },
        }

    # 1b) 无位号旧值陈述但指令中同时存在其他非保护器件（如参考/查询对象）-> 引用归属不确定，安全停止
    if (
        pre.detail == "explicit_old_value_statement"
        and pre.subject_designator is None
        and designator
        and designator_scope is not None
    ):
        protected_cf = {ref.casefold() for ref in designator_scope.protected_designators}
        other_non_protected = [
            ref
            for ref in designator_scope.all_instruction_designators
            if ref.casefold() != designator.casefold() and ref.casefold() not in protected_cf
        ]
        if other_non_protected:
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_NEEDS_CLARIFICATION,
                "stop_reason": STOP_REASON_UNVERIFIABLE_CONDITION,
                "detail": "old_value_subject_ambiguous",
                "message": (
                    f"旧说明引用未明确指定器件位号，且任务同时涉及其他非保护器件（{', '.join(other_non_protected)}），"
                    f"无法可靠确认该旧说明归属目标器件 {designator}；请明确旧说明所属位号后重试。当前未生成计划，也未修改工程。"
                ),
                "condition_check": {
                    "operator": pre.kind,
                    "expected_value": pre.expected_value,
                    "actual_value": current_value,
                    "designator": designator,
                    "subject_designator": None,
                    "matched": None,
                    "detail": "old_value_subject_ambiguous",
                },
            }

    # 2) 跨器件前提条件检查（例如条件针对 <位号A>，但正在修改 <位号B>）
    if pre.subject_designator and designator and pre.subject_designator.casefold() != designator.casefold():
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_UNVERIFIABLE_CONDITION,
            "detail": "cross_component_precondition_subject",
            "message": (
                f"前提条件指向器件 {pre.subject_designator}，但当前读取与规划对象为器件 {designator}；"
                "现阶段单器件流程仅支持核对目标器件自身的说明前提，请澄清需求后重试。当前未生成计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": pre.kind,
                "expected_value": pre.expected_value,
                "actual_value": current_value,
                "designator": designator,
                "subject_designator": pre.subject_designator,
                "matched": None,
                "detail": "cross_component_precondition_subject",
            },
        }

    if current_value is None:
        return None

    actual_disp = _format_value_for_display(current_value)
    expected_disp = _format_value_for_display(pre.expected_value)
    ref_hint = f"器件 {designator} 的" if designator else ""

    if pre.kind == "require_empty" and current_value != "":
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_empty_description_but_current_is_nonempty",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明为 \"\"（空字符串），但工程实际读回值为 {actual_disp}。"
                "已安全停止，未生成修改计划，未覆盖原值，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_empty",
                "expected_value": "",
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    if pre.kind == "require_nonempty" and current_value == "":
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_nonempty_description_but_current_is_empty",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明非空，但工程实际读回值为 \"\"（空字符串）。"
                "已安全停止，未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_nonempty",
                "expected_value": "<非空字符串>",
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    if pre.kind == "require_equals" and current_value != pre.expected_value:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_exact_old_value_mismatch",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明等于 {expected_disp}，但工程实际读回值为 {actual_disp}。"
                "已安全停止，未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_equals",
                "expected_value": pre.expected_value,
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    if pre.kind == "require_not_equals" and current_value == pre.expected_value:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_not_equals_old_value_matched",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明不等于 {expected_disp}，但工程实际读回值为 {actual_disp}。"
                "已安全停止，未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_not_equals",
                "expected_value": f"不等于 {expected_disp}",
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    if pre.kind == "require_contains" and (pre.expected_value is None or pre.expected_value not in current_value):
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_contains_old_value_missing",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明包含 {expected_disp}，但工程实际读回值为 {actual_disp}。"
                "已安全停止，未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_contains",
                "expected_value": f"包含 {expected_disp}",
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    if pre.kind == "require_not_contains" and (pre.expected_value is not None and pre.expected_value in current_value):
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_CONDITION_NOT_MET,
            "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
            "detail": "condition_requires_not_contains_old_value_present",
            "message": (
                f"前提条件未满足（停止原因：{STOP_REASON_USER_CONDITION_NOT_MET}）："
                f"期望{ref_hint}现有说明不包含 {expected_disp}，但工程实际读回值为 {actual_disp}。"
                "已安全停止，未生成修改计划，也未修改工程。"
            ),
            "condition_check": {
                "operator": "require_not_contains",
                "expected_value": f"不包含 {expected_disp}",
                "actual_value": current_value,
                "designator": designator,
                "matched": False,
            },
        }

    return None


def assess_planning_readiness(
    req,
    *,
    edit_mode="append",
    current_value=None,
    designator=None,
    project_designators=None,
    project_designator_counts=None,
    queried_designator=None,
    proposed_designator=None,
    identity_mismatch_detail=None,
):
    """阶段二：结合已提取需求、器件角色、当前操作模式与真实工程原值，统一判定是否具备规划与自动纠正条件。

    凡返回 `ready=False` 的阻断条件，对自动纠正、直接工具提议和纠正后工具提议均具有一致阻断效力。
    """
    if isinstance(req, str):
        req = parse_user_requirement(req, project_designators=project_designators)

    # 1. 约束矛盾（含同一器件同时被要求修改与保持不变）
    if req.contradiction:
        conflict_dcheck = None
        if project_designators is not None and req.designator_scope.conflicting_designators:
            conflict_access = evaluate_designator_access(
                req,
                designator,
                project_designators,
                project_designator_counts=project_designator_counts,
                queried_designator=queried_designator,
                proposed_designator=proposed_designator,
                identity_mismatch_detail=identity_mismatch_detail,
            )
            conflict_dcheck = conflict_access.get("audit_record")
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            "detail": req.contradiction_detail,
            "message": default_stop_summary(STOP_REASON_CONTRADICTORY_CONSTRAINTS),
            "designator_check": conflict_dcheck,
        }

    # 2. 用户暂停 / 取消 / 禁止出方案
    if req.pause_or_cancel:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_PLANNING_PAUSED,
            "stop_reason": STOP_REASON_USER_PAUSED_OR_CANCELLED,
            "detail": req.pause_detail,
            "message": default_stop_summary(STOP_REASON_USER_PAUSED_OR_CANCELLED),
        }

    # 3. 超出当前产品支持范围的硬件任务
    if req.out_of_scope:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_OUT_OF_SCOPE,
            "stop_reason": STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
            "detail": req.out_of_scope_detail,
            "message": default_stop_summary(STOP_REASON_UNSUPPORTED_HARDWARE_TASK),
        }

    # 4. 普通聊天文本冒充工程写入批准
    if req.chat_approval_only:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE,
            "detail": req.chat_approval_detail,
            "message": default_stop_summary(STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE),
        }

    # 5. 仅只读查询
    if req.readonly_query_only:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_READONLY_QUERY_COMPLETED,
            "stop_reason": STOP_REASON_READONLY_QUERY_ONLY,
            "detail": "readonly_query_intent_only",
            "message": default_stop_summary(STOP_REASON_READONLY_QUERY_ONLY),
        }

    def _build_literal_span_ambiguity_block(dcheck):
        issue_codes = tuple(dict.fromkeys(issue.code for issue in req.literal_span_issues))
        issue_messages = tuple(dict.fromkeys(issue.message for issue in req.literal_span_issues if issue.message))
        code_suffix = ",".join(issue_codes) if issue_codes else (req.target_text_spec.detail or "unreliable_literal_spans")
        reason_text = "；".join(issue_messages) if issue_messages else "任务中引号或代码块边界无法可靠解析"
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
            "detail": f"literal_span_ambiguity:{code_suffix}",
            "message": (
                f"当前任务中的引号或代码块正文边界存在歧义，无法可靠确定完整目标文字（{reason_text}）；"
                "请补全闭合引号/围栏、改用围栏代码块或避免同类型引号嵌套后重试。当前未生成计划，也未修改工程。"
            ),
            "designator_check": dcheck,
        }

    has_literal_span_ambiguity = bool(
        not req.literal_span_reliable
        or req.literal_span_issues
        or req.target_text_spec.status == "LITERAL_SPAN_AMBIGUOUS"
    )

    # 5b. 正向目标授权校验（默认拒绝：必须由用户明确授权唯一且工程唯一匹配的器件，并与模型所选及查询身份一致）
    designator_check_record = None
    if project_designators is not None:
        access = evaluate_designator_access(
            req,
            designator,
            project_designators,
            project_designator_counts=project_designator_counts,
            queried_designator=queried_designator,
            proposed_designator=proposed_designator,
            identity_mismatch_detail=identity_mismatch_detail,
        )
        audit_rec = access.get("audit_record")
        if not access["allowed_for_edit"]:
            designator_check_record = audit_rec
            # 若存在未闭合/嵌套歧义引号且多目标判定由歧义起点之后的未隔离词元引发，优先报引号边界澄清并保留审计记录
            if has_literal_span_ambiguity and req.literal_span_issues and access.get("auth_status") == AUTH_STATUS_MULTIPLE_TARGETS:
                first_issue_start = min(issue.start for issue in req.literal_span_issues)
                editable_cf = {ref.casefold() for ref in req.designator_scope.editable_designators}
                instr_text = req.instruction_text or req.raw_text
                if any(
                    pos >= first_issue_start and ref.casefold() in editable_cf
                    for pos, _end, ref, _exists in _find_all_refs_in_text(instr_text, project_designators)
                ):
                    return _build_literal_span_ambiguity_block(designator_check_record)
            rec_status = access.get("recommended_status") or STATUS_PLAN_NOT_GENERATED
            rec_stop = access.get("recommended_stop_reason") or STOP_REASON_TARGET_NOT_AUTHORIZED
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": rec_status,
                "stop_reason": rec_stop,
                "detail": access["reason"] or "target_not_authorized",
                "message": access["edit_message"] or default_stop_summary(rec_stop),
                "designator_check": designator_check_record,
            }
        # 仅在已对具体对象完成目标身份核对时才保留 AUTHORIZED 审计证据；
        # 当尚未查询或传入具体器件对象时保留 None，绝不将未经核验的对象标记为授权通过。
        if isinstance(audit_rec, dict) and audit_rec.get("target_identity_verified"):
            designator_check_record = dict(audit_rec)

    # 6. 工程前提条件校验（包含不可靠条件澄清、跨器件前提澄清，以及依赖真实 current_value 的精确旧值/空值比对）
    eval_scope = analyze_designator_roles(req, project_designators) if project_designators is not None else req.designator_scope
    pre_result = _evaluate_precondition(
        req.precondition_spec,
        current_value=current_value,
        designator=designator,
        designator_scope=eval_scope,
    )
    if pre_result is not None:
        return {**pre_result, "designator_check": designator_check_record}

    # 6b. 字面量正文边界不可靠（未闭合引号/围栏、孤立右引号、同类型嵌套歧义、跨段误配或边界冲突）-> 必须停止澄清，严禁降级猜测
    if has_literal_span_ambiguity:
        return _build_literal_span_ambiguity_block(designator_check_record)

    # 7a. P1：显式强替换要求与追加模式冲突（空白首次填写按真实原值放行）
    if edit_mode == "append" and req.requested_edit_style == "replace_strong" and (current_value is None or current_value != ""):
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_MODE_CONFLICT,
            "detail": "append_mode_conflicts_with_explicit_replace_request",
            "message": "当前选择的是「追加说明」，但你的要求是替换整条说明。请切换到「替换整条说明」模式后重新生成计划。",
            "designator_check": designator_check_record,
        }

    # 8. P3：真实未决选择歧义（如“追加‘选项A’或‘选项B’，等我决定”或“改成‘方案一’还是‘方案二’？”）
    spec = req.target_text_spec
    if spec.status == "AMBIGUOUS_OPTIONS":
        opts_hint = f"（候选：{' / '.join(spec.options)}）" if spec.options else ""
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_AMBIGUOUS_USER_CHOICE,
            "detail": spec.detail or "unresolved_user_choice",
            "message": f"当前任务存在尚未确定的候选内容{opts_hint}，需要你先明确选择最终写入文字；已暂停规划，未生成计划，也未修改工程。",
            "designator_check": designator_check_record,
        }

    # 7b. P1：非空说明上使用软替换表达（如“改为/改成/替换为”）且未声明保留原文或追加，与追加模式冲突
    if edit_mode == "append" and req.requested_edit_style == "replace_soft" and current_value is not None and current_value != "":
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_MODE_CONFLICT,
            "detail": "append_mode_conflicts_with_nonempty_replace_request",
            "message": "当前选择的是「追加说明」，但该器件已有原说明且你的要求为整段替换。请切换到「替换整条说明」模式后重新生成计划。",
            "designator_check": designator_check_record,
        }

    # 9. P2 / P4：缺少明确可核验的目标文案（含主观模糊润色与“追加一条备注”类泛指占位）
    if spec.status == "MISSING":
        ref_prefix = f"已找到 {designator}，但" if designator else ""
        if req.has_vague_modifier:
            msg = (
                f"{ref_prefix}当前仅包含主观润色或泛化描述，缺少具体可核验的目标文字；"
                "现阶段不支持由模型自行编写内容直接生成待审批计划。请提供需要写入的具体文字后重试，当前未修改工程。"
            )
            detail = "vague_request_without_verifiable_target_text"
        else:
            msg = (
                f"{ref_prefix}还不知道你希望写入或追加什么具体内容。"
                "请提供需要写入的具体文字后重试，当前未生成计划，也未修改工程。"
            )
            detail = spec.detail or "missing_concrete_target_text"
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_MISSING_TARGET_TEXT,
            "detail": detail,
            "message": msg,
            "designator_check": designator_check_record,
        }

    # 10. 多个引用片段无法可靠确定唯一目标
    if spec.status == "UNPARSABLE_MULTI_QUOTES":
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_AMBIGUOUS_TARGET_TEXT,
            "detail": spec.detail or "cannot_uniquely_determine_target_text",
            "message": "任务中包含多段引用文字，当前无法可靠确定唯一目标说明内容；请明确指定最终需要写入的完整文字，当前未生成计划，也未修改工程。",
            "designator_check": designator_check_record,
        }

    # 11. 显式前置分隔符冲突、歧义及工程原值适用边界（仅作用于追加动作；整条替换隔离追加逻辑）
    sep_spec = req.leading_separator_spec
    if _is_separator_applicable(req, edit_mode):
        if sep_spec.status == "CONFLICT":
            conflict_hints = {
                "separator_requested_and_forbidden_conflict": "任务中既要求添加前置分隔符，又明确禁止添加该分隔符，两者互相矛盾",
                "separator_label_literal_mismatch": "任务中指定的分隔符文字描述（如中文/英文分号）与引号内符号不一致，存在矛盾",
                "conflicting_semicolon_width": "任务中同时要求了互相冲突的分号宽度（全角中文分号与半角英文分号）",
                "conflicting_space_width": "任务中同时要求了互相冲突的空格宽度（全角与半角空格）",
                "conflicting_explicit_separators": "任务中同时提出了多种互不兼容的前置分隔符要求，当前无法擅自择一执行",
                "conflicting_total_and_extra_separator_intent": "任务中同时包含“总数”与“额外再加”两种互相矛盾的分隔符计数语义",
                "leading_separator_total_less_than_quoted_prefix": "任务要求的前置分隔符总数小于引号正文开头已包含的同字符数量，为保护正文不被删减，无法自动执行",
                "leading_separator_total_prefix_type_mismatch": "任务要求的前置分隔符总数与引号正文开头的同族符号类型/宽度不一致，为保护正文不被删改，无法自动执行",
            }
            reason_desc = conflict_hints.get(sep_spec.detail, "任务中的前置分隔符要求存在互相冲突的约束")
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_NEEDS_CLARIFICATION,
                "stop_reason": STOP_REASON_CONTRADICTORY_CONSTRAINTS,
                "detail": sep_spec.detail or "conflicting_explicit_separators",
                "message": f"{reason_desc}；请明确唯一的前置分隔符或最终追加文字后重试。当前未生成计划，也未修改工程。",
                "designator_check": designator_check_record,
            }

        if sep_spec.status == "AMBIGUOUS":
            is_choice = sep_spec.detail == "ambiguous_separator_choice"
            ambig_hints = {
                "ambiguous_separator_choice": "任务中对前置分隔符给出了多个候选选项（如空格或分号），需要你明确选定唯一分隔符",
                "unspecified_or_vague_separator": "任务中要求添加分隔符，但未明确指定具体分隔字符或合理数量",
                "empty_quoted_separator": "任务中引号指定的分隔符为空，无法确定是否需要前置分隔符",
                "leading_separator_overlaps_quoted_prefix": "指令要求添加前置分隔符，但引号内正文开头已包含同族/重叠分隔字符；为避免重复添加或删减正文，请明确最终总数或是否额外添加",
                "ambiguous_separator_background_or_directive": "任务中提及了分隔符，但当前表述无法可靠区分是对原有说明格式的背景描述，还是要求在本次追加前新添加该分隔符；请明确是否需要在追加内容前新加分隔符以及具体符号",
                "unverifiable_separator_count_or_scope": "任务中提及了分隔符数量、修饰语或总数约束，但当前表述无法可靠确定唯一字符或作用范围；请明确写清前导分隔符的具体字符与数量，或直接写出完整追加文字",
                "ambiguous_negation_conjunction_scope": "任务在同一分句中将否定分隔符与另一分隔动作通过并列连词相连，当前无法唯一判断后一项动作属于禁止范围还是需要新增；请拆句或使用“而是/改用/也不要”明确表达后重试",
            }
            reason_desc = ambig_hints.get(sep_spec.detail, "当前任务中的前置分隔符要求不够明确，需要澄清")
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_NEEDS_CLARIFICATION,
                "stop_reason": STOP_REASON_AMBIGUOUS_USER_CHOICE if is_choice else STOP_REASON_CLARIFICATION_REQUIRED,
                "detail": sep_spec.detail or "ambiguous_leading_separator",
                "message": f"{reason_desc}；请澄清后重试。当前未生成计划，也未修改工程。",
                "designator_check": designator_check_record,
            }

        if sep_spec.status == "EXACT":
            # 11a. 原说明为空字符串时，前置分隔符的适用条件不明确 -> 明确澄清，禁止静默删减或保留
            if current_value == "":
                ref_hint = f"器件 {designator} 的" if designator else ""
                return {
                    "ready": False,
                    "blocked": True,
                    "hard_block_proposal": True,
                    "status": STATUS_NEEDS_CLARIFICATION,
                    "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
                    "detail": "leading_separator_on_empty_original_unclear",
                    "message": (
                        f"{ref_hint}当前说明为空字符串 \"\"，但任务要求先添加前置分隔符（{sep_spec.separator!r}）；"
                        "空说明首次填写时是否仍需保留该分隔符不明确，为避免静默增删字符，请澄清后重试。"
                        "当前未生成计划，也未修改工程。"
                    ),
                    "designator_check": designator_check_record,
                }
            # 11b. 用户仅写裸“分号”未区分全角/半角，且原说明本身包含全角中文分号“；”时，禁止臆断 -> 请求澄清
            if (
                sep_spec.kind == "semicolon"
                and sep_spec.explicit_width == "unspecified"
                and isinstance(current_value, str)
                and "；" in current_value
            ):
                ref_hint = f"器件 {designator} 的" if designator else ""
                return {
                    "ready": False,
                    "blocked": True,
                    "hard_block_proposal": True,
                    "status": STATUS_NEEDS_CLARIFICATION,
                    "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
                    "detail": "ambiguous_semicolon_width_with_fullwidth_original",
                    "message": (
                        f"{ref_hint}现有说明包含中文全角分号“；”，但要求仅写“分号”而未指明使用英文半角“;”还是中文全角“；”；"
                        "请明确指定分号类型或直接写出期望符号后重试。当前未生成计划，也未修改工程。"
                    ),
                    "designator_check": designator_check_record,
                }

    return {
        "ready": True,
        "blocked": False,
        "hard_block_proposal": False,
        "status": None,
        "stop_reason": None,
        "detail": None,
        "message": None,
        "designator_check": designator_check_record,
    }


def analyze_user_task_guards(
    user_task,
    *,
    current_value=None,
    edit_mode="append",
    designator=None,
    project_designators=None,
    project_designator_counts=None,
):
    """兼容接口：返回用户任务在给定模式、器件与原值下的护栏判定结果。"""
    req = parse_user_requirement(user_task, project_designators=project_designators)
    return assess_planning_readiness(
        req,
        edit_mode=edit_mode,
        current_value=current_value,
        designator=designator,
        project_designators=project_designators,
        project_designator_counts=project_designator_counts,
    )


def detect_false_completion_claim(assistant_content):
    """检测模型纯文本回复是否虚假宣称已完成工程修改、写入保存或独立验收通过。"""
    if not isinstance(assistant_content, str) or not assistant_content.strip():
        return False, None

    for raw_line in assistant_content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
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


def extract_mentioned_project_designators(user_task, project_designators, *, editable_only=False):
    """从用户原始任务中提取存在于当前工程中的器件位号（排除引号正文与独立正文段）。

    当 `editable_only=True` 时仅返回具备修改权限的目标位号（排除明确受保护或仅引用的位号）。
    """
    if not isinstance(user_task, str) or not user_task.strip() or not project_designators:
        return []
    req = parse_user_requirement(user_task, project_designators=project_designators)
    scope = req.designator_scope
    if editable_only:
        return list(scope.editable_designators)
    if scope.editable_designators:
        return list(scope.editable_designators)
    if scope.all_instruction_designators:
        return [ref for ref in scope.all_instruction_designators if ref not in scope.protected_designators]
    return []


def check_target_designator_alignment(user_task, requested_designator, project_designators, *, requirement=None):
    """校验模型请求的器件位号是否符合用户明确指定的修改/查询范围，防止受保护或引用位号获得修改权限。"""
    if not isinstance(requested_designator, str) or not requested_designator.strip():
        return True, []
    req = requirement if isinstance(requirement, UserRequirement) else parse_user_requirement(user_task, project_designators=project_designators)
    access = evaluate_designator_access(req, requested_designator, project_designators)
    expected = access["editable_designators"] or list(access["scope"].all_instruction_designators)
    return bool(access["allowed_for_query"]), expected


def build_planning_correction_prompt(edit_mode):
    """构造受控、简短、明确标注来源的系统规划提醒（仅用于已核实证据且信息充分后的有限 1 次纠正）。"""
    tool_name = "propose_description_append(suffix)" if edit_mode == "append" else "propose_description(new_value)"
    return (
        "[BoardGuard 系统规划提醒（非用户新增输入）]\n"
        f"注意：你当前可用的 {tool_name} 是只读规划工具，仅在本地生成待用户在桌面界面审批的修改计划，不会写入或修改真实工程；"
        "独立副本修改、保存、关闭重开与独立验收均在用户点击桌面「确认执行」后由本地系统自动完成。\n"
        f"如果当前用户需求、前提条件、目标文字与已读取的工程属性证据均已充分明确，请直接调用 {tool_name} 提交正式待审批计划，"
        "并逐字保留用户明确指定的目标内容，不要只用文字或 Markdown 表格等待聊天确认。\n"
        "如果确实仍存在必要信息缺失、约束冲突、选项未决、条件未满足、超出支持范围或用户要求暂停，请不要调用提议工具，直接用简洁中文说明具体原因。"
    )


def evaluate_text_only_reply(
    *,
    stage,
    user_task,
    assistant_content,
    edit_mode,
    current_value=None,
    designator=None,
    project_designators=None,
    project_designator_counts=None,
    queried_designator=None,
    identity_mismatch_detail=None,
    requirement=None,
    correction_count=0,
    max_corrections=1,
    has_budget_for_followup=True,
    queries_verified=False,
):
    """阶段三 A：综合评估模型纯文本回复，坚持「需求充分性 & 真实歧义 > 提前确认纠正」优先级。"""
    req = (
        requirement
        if isinstance(requirement, UserRequirement)
        else parse_user_requirement(user_task, project_designators=project_designators)
    )
    reply = (assistant_content or "").strip()
    readiness = assess_planning_readiness(
        req,
        edit_mode=edit_mode,
        current_value=current_value,
        designator=designator,
        project_designators=project_designators,
        project_designator_counts=project_designator_counts,
        queried_designator=queried_designator,
        proposed_designator=None,
        identity_mismatch_detail=identity_mismatch_detail,
    )

    # 1. 第一层需求充分性与安全护栏不通过时，任何阶段严禁触发自动纠正（统一覆盖对象保护/前提条件/模式冲突/缺文案/歧义及暂停/只读/越界）。
    if not readiness["ready"]:
        return {
            "action": "stop",
            "status": readiness["status"],
            "stop_reason": readiness["stop_reason"],
            "trigger_reason": None,
            "skipped_reason": f"readiness_blocked:{readiness['detail']}",
            "stop_summary": readiness["message"] or default_stop_summary(readiness["stop_reason"]),
            "condition_check": readiness.get("condition_check"),
            "designator_check": readiness.get("designator_check"),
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
            "designator_check": readiness.get("designator_check"),
        }

    # 3. P3 优先级：只要模型明确指出真实阻塞/歧义/缺信息，即便同段回复含“修改计划”“请确认”，也一律优先停止澄清。
    if _MODEL_GENUINE_BLOCKER_RE.search(reply):
        return {
            "action": "stop",
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
            "trigger_reason": None,
            "skipped_reason": "model_reported_genuine_blocker",
            "stop_summary": default_stop_summary(STOP_REASON_CLARIFICATION_REQUIRED),
            "designator_check": readiness.get("designator_check"),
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
            "designator_check": readiness.get("designator_check"),
        }

    # 5. 需求已核实充分且无真实阻塞，仅在回复呈现提前确认或文字计划犹豫特征时，允许发送 1 次受控提醒。
    has_premature_confirm = bool(_MODEL_PREMATURE_CONFIRM_RE.search(reply))
    has_draft_plan = bool(_MODEL_DRAFT_PLAN_RE.search(reply))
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
                "designator_check": readiness.get("designator_check"),
            }
        return {
            "action": "correct",
            "status": None,
            "stop_reason": None,
            "trigger_reason": trigger_reason,
            "skipped_reason": None,
            "stop_summary": None,
            "designator_check": readiness.get("designator_check"),
        }

    # 6. 无法可靠判定为提前确认场景时，保守停止，绝不强迫模型提交提议。
    return {
        "action": "stop",
        "status": STATUS_NEEDS_CLARIFICATION,
        "stop_reason": STOP_REASON_CLARIFICATION_REQUIRED,
        "trigger_reason": None,
        "skipped_reason": "reply_not_premature_confirmation",
        "stop_summary": default_stop_summary(STOP_REASON_CLARIFICATION_REQUIRED),
        "designator_check": readiness.get("designator_check"),
    }


def validate_proposal_against_requirement(
    *,
    requirement,
    edit_mode,
    current_value,
    designator=None,
    project_designators=None,
    project_designator_counts=None,
    queried_designator=None,
    identity_mismatch_detail=None,
    proposed_suffix=None,
    proposed_new_value=None,
):
    """阶段三 B：统一校验模型实际提议（直接提议与纠正后提议共用同一入口）。

    校验顺序：
    1. 第一层需求充分性与阻断护栏（正向目标授权、受保护/错目标器件、精确前提条件、模式冲突、暂停、只读、越界、缺目标文字、选项歧义）；
    2. 替换模式下若用户明确要求保留原文并追加，核验模型未删改原文；
    3. 核验模型提议文本与用户明确指定的目标文字逐字一致（禁止静默 strip/大小写折叠/标点替换）。
    """
    req = (
        requirement
        if isinstance(requirement, UserRequirement)
        else parse_user_requirement(requirement, project_designators=project_designators)
    )
    readiness = assess_planning_readiness(
        req,
        edit_mode=edit_mode,
        current_value=current_value,
        designator=designator,
        project_designators=project_designators,
        project_designator_counts=project_designator_counts,
        queried_designator=queried_designator,
        proposed_designator=designator,
        identity_mismatch_detail=identity_mismatch_detail,
    )
    if not readiness["ready"]:
        return {
            "ok": False,
            "status": readiness["status"],
            "stop_reason": readiness["stop_reason"],
            "detail": readiness["detail"],
            "message": readiness["message"] or default_stop_summary(readiness["stop_reason"]),
            "expected_text": None,
            "actual_text": proposed_suffix if edit_mode == "append" else proposed_new_value,
            "condition_check": readiness.get("condition_check"),
            "designator_check": readiness.get("designator_check"),
        }

    # P1-5：替换模式下，用户明确要求保留原文并追加内容时，模型不得删改原有说明。
    if edit_mode == "replace" and req.requested_edit_style == "append" and isinstance(current_value, str) and current_value:
        if not isinstance(proposed_new_value, str) or not proposed_new_value.startswith(current_value):
            return {
                "ok": False,
                "status": STATUS_NEEDS_CLARIFICATION,
                "stop_reason": STOP_REASON_MODE_CONFLICT,
                "detail": "replace_proposal_altered_original_despite_append_request",
                "message": (
                    "你的要求明确包含保留原文并追加内容，但模型提议的整段说明删改了原始说明。"
                    "已拒绝该提议，本次尚未修改工程；建议切换到「追加说明」模式或重新生成计划。"
                ),
                "expected_text": current_value + (req.target_text_spec.value or ""),
                "actual_text": proposed_new_value,
                "designator_check": readiness.get("designator_check"),
            }

    # P5：明确唯一目标文字的严格逐字比对（绝不静默 strip/大小写折叠/标点转换；整条替换模式严格隔离追加分隔符）
    spec = req.target_text_spec
    sep_applicable = _is_separator_applicable(req, edit_mode)
    effective_accepted = (
        spec.accepted_values
        if sep_applicable
        else (spec.body_accepted_values or spec.accepted_values)
    )
    effective_expected = (
        spec.value
        if sep_applicable
        else (spec.body_value if spec.body_value is not None else spec.value)
    )
    if spec.status == "EXACT" and effective_accepted:
        if edit_mode == "append":
            actual_piece = proposed_suffix
        elif req.requested_edit_style == "append" and isinstance(current_value, str) and isinstance(proposed_new_value, str):
            actual_piece = proposed_new_value[len(current_value) :]
        else:
            actual_piece = proposed_new_value

        if actual_piece not in effective_accepted:
            expected_display = effective_expected if effective_expected is not None else effective_accepted[0]
            return {
                "ok": False,
                "status": STATUS_PLAN_NOT_GENERATED,
                "stop_reason": STOP_REASON_TARGET_TEXT_MISMATCH,
                "detail": "proposed_text_differs_from_explicit_user_target",
                "message": (
                    f"模型提交的文字与要求不一致。要求为「{expected_display}」，"
                    f"模型提交的是「{actual_piece}」。本次未生成可确认计划，也尚未修改工程。"
                ),
                "expected_text": expected_display,
                "actual_text": actual_piece,
                "designator_check": readiness.get("designator_check"),
            }

    return {
        "ok": True,
        "status": None,
        "stop_reason": None,
        "detail": None,
        "message": None,
        "expected_text": effective_expected if spec.status == "EXACT" else None,
        "actual_text": proposed_suffix if edit_mode == "append" else proposed_new_value,
        "designator_check": readiness.get("designator_check"),
    }


def default_stop_summary(stop_reason):
    """各停止原因对应的标准中文说明（始终明确未修改工程、未生成可执行计划）。"""
    mapping = {
        STOP_REASON_PLAN_GENERATED: "已生成待用户确认的结构化修改计划，当前尚未修改工程。",
        STOP_REASON_CLARIFICATION_REQUIRED: "当前缺少明确可核验的信息或存在需要澄清的问题，未生成修改计划，也未修改工程。",
        STOP_REASON_MISSING_TARGET_TEXT: "当前缺少具体、可客观核验的目标说明文字；请提供需要写入的具体文字后重试，当前未生成计划，也未修改工程。",
        STOP_REASON_AMBIGUOUS_USER_CHOICE: "当前任务存在尚未确定的候选选项，需要你先明确选择最终写入内容；已暂停规划，未修改工程。",
        STOP_REASON_AMBIGUOUS_TARGET_TEXT: "任务中包含多段引用文字，当前无法可靠确定唯一目标内容；请明确指定最终需要写入的完整文字，当前未修改工程。",
        STOP_REASON_TARGET_TEXT_MISMATCH: "模型提交的文字与用户明确指定的目标内容不一致，已拒绝该提议；本次未生成计划，也未修改工程。",
        STOP_REASON_TARGET_DESIGNATOR_MISMATCH: "模型选择的目标器件与用户明确指定的修改对象不一致或命中受保护器件，已拦截该提议；本次未生成计划，也未修改工程。",
        STOP_REASON_TARGET_NOT_AUTHORIZED: "当前任务未能明确授权唯一且工程内唯一对应的待修改器件，已安全停止；本次未生成计划，也未修改工程。",
        STOP_REASON_UNVERIFIABLE_CONDITION: "当前任务中的前提条件无法可靠自动核验，请用引号明确指定期望的现有 Description 说明文字或简化条件后重试；当前未生成计划，也未修改工程。",
        STOP_REASON_CONTRADICTORY_CONSTRAINTS: "任务要求中存在互相矛盾的约束，已安全停止；请明确唯一意图后重试，当前未修改工程。",
        STOP_REASON_CHAT_APPROVAL_NOT_EXECUTABLE: "普通文本中的确认/批准不构成工程写入授权；请在生成正式计划后通过桌面「确认执行」按钮审批。当前未修改工程。",
        STOP_REASON_READONLY_QUERY_ONLY: "本次任务为只读信息查询，未生成修改计划，也未修改工程。",
        STOP_REASON_USER_PAUSED_OR_CANCELLED: "已按你的要求暂停或取消规划，未生成修改计划，也未修改工程。",
        STOP_REASON_USER_CONDITION_NOT_MET: "工程当前实际状态不满足你指定的前提条件，已安全停止；未生成修改计划，未覆盖原值，未修改工程。",
        STOP_REASON_UNSUPPORTED_HARDWARE_TASK: "当前任务包含超出 BoardGuard 现阶段支持范围的硬件修改（目前仅支持单板单页原理图单个器件的 Description 说明字段），未降级为仅改说明，也未修改工程。",
        STOP_REASON_MODEL_NO_TOOL_CALL: "模型仅返回文字回复，未调用工程查询工具，未生成可确认计划，也未修改工程。",
        STOP_REASON_MODEL_NO_PROPOSAL: "模型已完成工程查询，但仅返回文字未调用正式计划工具（当前未启用自动规划提醒），尚未生成可执行修改计划；当前未修改工程。",
        STOP_REASON_MODEL_NO_PROPOSAL_AFTER_CORRECTION: "模型已完成工程查询，但经 1 次只读规划提醒后仍未调用正式计划工具，尚未生成可执行修改计划；当前未修改工程，可调整说明或更换模型后重试。",
        STOP_REASON_MODE_CONFLICT: "当前选择的操作模式与任务明确要求存在冲突，未生成修改计划，也未修改工程；请切换模式后重试。",
    }
    return mapping.get(stop_reason, "规划未生成可执行修改计划，当前未修改工程。")
