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

# 规划结果停止原因常量（供审计日志与桌面状态区分使用）
STOP_REASON_PLAN_GENERATED = "PLAN_GENERATED"
STOP_REASON_CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
STOP_REASON_MISSING_TARGET_TEXT = "MISSING_TARGET_TEXT"
STOP_REASON_AMBIGUOUS_USER_CHOICE = "AMBIGUOUS_USER_CHOICE"
STOP_REASON_AMBIGUOUS_TARGET_TEXT = "AMBIGUOUS_TARGET_TEXT"
STOP_REASON_TARGET_TEXT_MISMATCH = "TARGET_TEXT_MISMATCH"
STOP_REASON_TARGET_DESIGNATOR_MISMATCH = "TARGET_DESIGNATOR_MISMATCH"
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

# 统一界定符扫描：代码块、各类引号、行内反引号与独立方括号/六角括号
# 按最左优先匹配；外层引号内的嵌套方括号/六角括号作为文字本体保留，不拆开。
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\r?\n([\s\S]*?)```")
_LITERAL_SPAN_RE = re.compile(
    r"(?P<fence>```[^\n]*\r?\n(?P<fence_body>[\s\S]*?)```)"
    r"|(?P<cdq>“(?P<cdq_body>[^”\r\n]*)”)"
    r"|(?P<csq>‘(?P<csq_body>[^’\r\n]*)’)"
    r"|(?P<corner1>「(?P<corner1_body>[^」\r\n]*)」)"
    r"|(?P<corner2>『(?P<corner2_body>[^』\r\n]*)』)"
    r"|(?P<adq>\"(?P<adq_body>[^\"\r\n]*)\")"
    r"|(?P<bt>`(?P<bt_body>[^`\r\n]+)`)"
    r"|(?<![A-Za-z0-9])(?P<asq>'(?P<asq_body>[^'\r\n]+)')(?![A-Za-z0-9])"
    r"|(?P<sq>\[(?P<sq_body>[^\]\r\n]+)\])"
    r"|(?P<lens>【(?P<lens_body>[^】\r\n]+)】)"
)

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

# 5b) 器件位号角色区分（修改对象 vs 保护对象 vs 只读查询对象 vs 引用正文）
_DESIGNATOR_EXCEPTION_SPAN_RE = re.compile(r"除(?:了)?[^，,。！？；;]{1,28}(?:以外|之外|外)")
_DESIGNATOR_SUBSPLIT_RE = re.compile(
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
    r"(?:不要|别|不得|严禁|禁止|切勿|不能|不可|勿|请勿|无需|不用|不允许|未授权)(?:去)?(?:修改|改动|改|动|变更|触碰|覆盖|更新|替换|编辑|操作|追加|填写)|"
    r"(?:不动|不变|保持原样|保持不变|维持原样|不可修改|不可改动|不改|勿改|勿动|禁止修改|不得修改|禁止改动|不得改动))"
)
_PRESERVE_ORIG_FOR_APPEND_RE = re.compile(
    r"保留.{0,16}(?:原(?:来|有|先)?的?(?:说明|备注|文本|文字|内容|Description)|原文)(?!.{0,6}(?:不动|不变|原样))"
)
_EDIT_DIRECTIVE_FOR_REF_RE = re.compile(
    r"(?:(?:只|仅|单独|专门|仅限|仅允许)?(?:修改|改动|改|更新|替换|编辑|填写|填入|填成|写成|写入|追加|附加|拼接|补充|设为|设置为)|"
    r"(?:只|仅)(?:给|把|将|对|在)|末尾加|后面加|加上|改为|改成|替换为|替换成|更新为|更新成|修改为|修改成)"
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
_FORBID_LEADING_SPACE_RE = re.compile(r"(?:紧跟原文|不(?:额外)?(?:添加|加|留|带)空格|无前导空格|不要空格)")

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
    role: str = "unclassified"  # target_value | old_value | forbidden_value | example_value | meta_ref | condition_value | choice_option | unclassified


@dataclass
class TargetTextSpec:
    status: str  # "EXACT" | "AMBIGUOUS_OPTIONS" | "MISSING" | "UNPARSABLE_MULTI_QUOTES"
    value: str | None = None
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
    target_text_spec: TargetTextSpec = field(default_factory=lambda: TargetTextSpec(status="MISSING"))


def _split_clauses(text):
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(text or "") if part and part.strip()]


def _has_negation_before(clause, pos, window=14):
    start = max(0, pos - window)
    prefix = clause[start:pos]
    return bool(_NEGATED_SCOPE_PREFIX_RE.search(prefix))


def _extract_standalone_block(text):
    """提取独立引出句后的多行/单行正文段落（如「请首次填写以下备注：\\n\\n<正文>\\n\\n请严格遵守...」）。

    返回 (block_text, start_idx, end_idx) 或 (None, None, None)。保留块内空格与换行。
    """
    if not text or "\n" not in text:
        return None, None, None

    lines = text.splitlines(keepends=True)
    offsets = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    for idx, line in enumerate(lines):
        stripped_line = line.strip()
        if not stripped_line or not _BLOCK_INTRO_LINE_RE.search(stripped_line):
            continue
        # 跳过空行，找到正文首行
        body_start_idx = idx + 1
        while body_start_idx < len(lines) and not lines[body_start_idx].strip():
            body_start_idx += 1
        if body_start_idx >= len(lines):
            continue
        first_body = lines[body_start_idx].strip()
        if first_body.startswith("```"):
            # 代码块由 _LITERAL_SPAN_RE 统一处理
            continue
        if _BLOCK_STOP_HEADER_RE.search(first_body):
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
        # 仅剥离段尾用于分段的换行符，保留段内所有换行与行内首尾空格
        block_val = raw_block[:-2] if raw_block.endswith("\r\n") else (raw_block[:-1] if raw_block.endswith("\n") else raw_block)
        if block_val.strip():
            start_offset = offsets[body_start_idx]
            end_offset = offsets[body_end_idx - 1] + len(lines[body_end_idx - 1])
            return block_val, start_offset, end_offset
    return None, None, None


def _extract_literal_spans(text, *, masked_ranges=()):
    """按统一界定符扫描字面量片段，完整保留引号或代码块内部的空格、换行、大小写与标点。"""
    spans = []
    for m in _LITERAL_SPAN_RE.finditer(text or ""):
        start, end = m.span()
        if any(not (end <= ms or start >= me) for ms, me in masked_ranges):
            continue
        if m.group("fence") is not None:
            body = m.group("fence_body")
            if body.endswith("\r\n"):
                body = body[:-2]
            elif body.endswith("\n"):
                body = body[:-1]
            kind = "fence"
            inner = body
        elif m.group("cdq") is not None:
            kind, inner = "quote", m.group("cdq_body")
        elif m.group("csq") is not None:
            kind, inner = "quote", m.group("csq_body")
        elif m.group("corner1") is not None:
            kind, inner = "quote", m.group("corner1_body")
        elif m.group("corner2") is not None:
            kind, inner = "quote", m.group("corner2_body")
        elif m.group("adq") is not None:
            kind, inner = "quote", m.group("adq_body")
        elif m.group("bt") is not None:
            kind, inner = "quote", m.group("bt_body")
        elif m.group("asq") is not None:
            kind, inner = "quote", m.group("asq_body")
        elif m.group("sq") is not None:
            # 仅当无引号方括号/六角括号后紧接分隔符、空白或结尾时才视为独立字面量；
            # 若后接连续正文（如“为：【标签】请复核...”），保留整段交给行内冒号规则提取完整文本。
            tail_char = text[end : end + 1]
            if tail_char and tail_char not in " \t\r\n，,。！？；;!?）)》>":
                continue
            kind, inner = "bracket", m.group(0)
        else:
            tail_char = text[end : end + 1]
            if tail_char and tail_char not in " \t\r\n，,。！？；;!?）)》>":
                continue
            kind, inner = "bracket", m.group(0)

        has_lead_sp = start > 0 and text[start - 1] == " "
        spans.append(
            LiteralSpan(
                start=start,
                end=end,
                raw=m.group(0),
                inner=inner,
                kind=kind,
                has_leading_space_before=has_lead_sp,
            )
        )
    return spans


def _build_stripped_text(text, spans, block_range, *, keep_short_designator=False, meta_only_designator=False):
    """屏蔽已提取的字面量与目标正文段落，防止目标文字内部的“不要修改/确认/封装”等词误触发护栏或泄露为修改位号。"""
    pieces = []
    masked = []
    if block_range is not None:
        masked.append((block_range[0], block_range[1], " "))
    for sp in spans:
        if meta_only_designator:
            if sp.role == "meta_ref" and sp.kind == "quote" and _BARE_DESIGNATOR_RE.match(sp.inner.strip()):
                masked.append((sp.start, sp.end, f" {sp.inner.strip()} "))
            else:
                masked.append((sp.start, sp.end, " "))
        elif keep_short_designator and sp.kind == "quote" and _BARE_DESIGNATOR_RE.match(sp.inner.strip()):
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
    """将已识别的字面量与独立正文段替换为 <<SPAN_i>> / <<BLOCK>>，避免引号内部标点与控制词破坏外层子句切分。"""
    pieces = []
    masked = []
    if block_range is not None:
        masked.append((block_range[0], block_range[1], " <<BLOCK>> "))
    for idx, sp in enumerate(spans):
        masked.append((sp.start, sp.end, f"<<SPAN_{idx}>>"))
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


def _find_refs_in_text(text, project_designators=None):
    """提取文本中出现的所有候选器件位号（提供工程位号清单时严格按工程清单匹配）。"""
    if not text:
        return []
    if project_designators:
        known = [str(ref).strip() for ref in project_designators if isinstance(ref, str) and str(ref).strip()]
        hits = []
        for ref in known:
            bound = r"[A-Za-z0-9_]" if ("-" in ref or "." in ref) else r"[A-Za-z0-9_.-]"
            pat = re.compile(rf"(?<!{bound}){re.escape(ref)}(?!{bound})", re.IGNORECASE)
            for m in pat.finditer(text):
                hits.append((m.start(), m.end(), ref))
        hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        return hits
    hits = []
    for m in _GENERIC_REF_TOKEN_RE.finditer(text):
        hits.append((m.start(), m.end(), m.group(0)))
    return hits


def _find_all_refs_in_text(text, project_designators=None):
    """同时提取工程中实际存在的位号与用户明确写出但工程中不存在的位号。

    返回非重叠的 `(start, end, ref_text, exists_in_project)` 列表：
    - 工程内实际存在的位号按工程原大小写规范化；
    - 工程中不存在的位号保留用户书写原样，且排除型号/料号/编号/版本/封装/电气参数误判。
    """
    if not text:
        return []
    known = [str(ref).strip() for ref in (project_designators or []) if isinstance(ref, str) and str(ref).strip()]
    known_by_cf = {ref.casefold(): ref for ref in known}

    hits = []
    occupied = []

    def _overlaps(s, e):
        return any(not (e <= os_ or s >= oe_) for os_, oe_ in occupied)

    # 1) 优先匹配工程中实际存在的位号（按长度降序避免前缀截断）
    for ref in sorted(known, key=len, reverse=True):
        bound = r"[A-Za-z0-9_]" if ("-" in ref or "." in ref) else r"[A-Za-z0-9_.-]"
        pat = re.compile(rf"(?<!{bound}){re.escape(ref)}(?!{bound})", re.IGNORECASE)
        for m in pat.finditer(text):
            s, e = m.span()
            if _overlaps(s, e):
                continue
            occupied.append((s, e))
            hits.append((s, e, ref, True))

    # 2) 匹配带“位号/器件/元件”显式前缀的缺失位号
    for m in _EXPLICIT_LABELLED_REF_RE.finditer(text):
        token = m.group(1)
        s, e = m.span(1)
        if _overlaps(s, e):
            continue
        if token.casefold() in known_by_cf:
            occupied.append((s, e))
            hits.append((s, e, known_by_cf[token.casefold()], True))
            continue
        occupied.append((s, e))
        hits.append((s, e, token, False))

    # 3) 匹配指令文本中裸写的标准 EDA 器件位号，跳过非位号元标签前缀（料号/型号/编号/版本/封装等）
    for m in _STANDARD_REF_TOKEN_RE.finditer(text):
        token = m.group(0)
        s, e = m.span()
        if _overlaps(s, e):
            continue
        left_ctx = text[max(0, s - 16) : s]
        if _NON_DESIGNATOR_LEFT_RE.search(left_ctx):
            continue
        if token.casefold() in known_by_cf:
            occupied.append((s, e))
            hits.append((s, e, known_by_cf[token.casefold()], True))
            continue
        occupied.append((s, e))
        hits.append((s, e, token, False))

    hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    return hits


def _suggest_project_designators(missing_refs, project_designators, *, limit=6):
    """从当前工程真实位号清单中筛选与缺失目标同前缀的候选器件，仅供提示参考，绝不自动替换。"""
    known = [str(ref).strip() for ref in (project_designators or []) if isinstance(ref, str) and str(ref).strip()]
    if not known or not missing_refs:
        return []
    prefixes = set()
    for ref in missing_refs:
        m = _REF_PREFIX_SPLIT_RE.match(str(ref).strip())
        if m:
            prefixes.add(m.group(1).casefold())
    if not prefixes:
        return []

    def _nat_key(ref_str):
        m = _REF_PREFIX_SPLIT_RE.match(ref_str)
        if m:
            return (m.group(1).casefold(), int(m.group(2)), m.group(3).casefold())
        return (ref_str.casefold(), 0, "")

    matched = []
    for ref in known:
        m = _REF_PREFIX_SPLIT_RE.match(ref)
        if m and m.group(1).casefold() in prefixes:
            matched.append(ref)
    matched.sort(key=_nat_key)
    return matched[:limit]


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


def _extract_precondition(raw_text, placeholder_text, spans, project_designators=None):
    """基于占位文本结构化提取前提条件（空值/非空/明确字面量比较/不可靠条件）。

    同步将已确认用于条件比较的字面量片段标记为 `role = "condition_value"`，避免其被误当目标写入内容。
    """
    segments = [seg.strip() for seg in _COND_SEGMENT_SPLIT_RE.split(placeholder_text or "") if seg and seg.strip()]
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
            same_kind = existing.kind == item.kind and existing.expected_value == item.expected_value
            both_empty = (
                (existing.kind == "require_empty" and item.kind == "require_equals" and item.expected_value == "")
                or (item.kind == "require_empty" and existing.kind == "require_equals" and existing.expected_value == "")
            )
            if same_kind or both_empty:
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


def _classify_spans_and_extract_target(text, stripped_text, spans, block_text, *, forbid_leading_space, user_deferred_decision):
    """统一区分原值、目标值、禁止写入值、举例、元引用、条件比较值、待选多选项与缺失文案。"""
    # 1. 若用户明确表示尚未选好/等我决定，且无独立定稿段落，直接判为未决选择歧义
    #    同时扫描所有由“或/还是/或者”直接相连的字面量对（位于引号外，排除已归入条件比较值的片段）
    choice_indices = set()
    for idx in range(len(spans) - 1):
        if spans[idx].role == "condition_value" or spans[idx + 1].role == "condition_value":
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
            options=tuple(sp.inner for sp in spans if sp.kind in ("quote", "fence") and sp.role != "condition_value"),
            extraction_method="user_deferred_decision",
            detail="user_reserved_choice_decision",
        )

    # 2. 若存在明确引出的独立正文段落（如「首次填写以下备注：\n\n<正文>」），优先作为唯一精确目标
    if block_text is not None:
        return TargetTextSpec(
            status="EXACT",
            value=block_text,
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

    if len(target_spans) == 1:
        chosen = target_spans[0]
        if not chosen.inner.strip():
            return TargetTextSpec(status="MISSING", detail="empty_quoted_target_text")
        accepted = _accepted_for_span(chosen)
        return TargetTextSpec(
            status="EXACT",
            value=accepted[0],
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
    colon_match = _INLINE_COLON_TARGET_RE.search(text)
    if colon_match:
        colon_val = colon_match.group(1)
        if colon_val.strip() and not _GENERIC_PLACEHOLDER_TARGET_RE.match(colon_val.strip()) and not _VAGUE_MODIFIER_RE.search(colon_val.strip()):
            return TargetTextSpec(
                status="EXACT",
                value=colon_val,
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


def _detect_pause_cancel_or_contradiction(stripped_text):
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
            refs_in_no_change = [ref.casefold() for _, _, ref in _find_refs_in_text(clause)]
            if refs_in_no_change:
                no_change_desc_refs.extend(refs_in_no_change)
            else:
                has_generic_no_change_desc = True
        if _AFFIRMATIVE_PLAN_IMPERATIVE_RE.search(clause):
            has_affirmative_plan = True
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(clause) and not _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            has_affirmative_desc_edit = True
            edit_desc_refs.extend(ref.casefold() for _, _, ref in _find_refs_in_text(clause))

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
        if _EXPLICIT_APPEND_STYLE_RE.search(effective_clause):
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


def evaluate_designator_access(requirement, requested_designator, project_designators):
    """统一评估某器件位号是否允许「只读查询」与「生成修改计划」（严格保留工程中不存在的明确目标身份）。"""
    req = requirement if isinstance(requirement, UserRequirement) else parse_user_requirement(requirement, project_designators=project_designators)
    scope = analyze_designator_roles(req, project_designators) if project_designators is not None else req.designator_scope
    missing_targets = list(scope.missing_editable_designators)
    suggestions = _suggest_project_designators(missing_targets or list(scope.missing_instruction_designators), project_designators)

    if not isinstance(requested_designator, str) or not requested_designator.strip():
        return {
            "allowed_for_query": True,
            "allowed_for_edit": True,
            "reason": None,
            "query_reason": None,
            "message": None,
            "edit_message": None,
            "editable_designators": list(scope.editable_designators),
            "existing_editable_designators": list(scope.existing_editable_designators),
            "missing_target_designators": missing_targets,
            "protected_designators": list(scope.protected_designators),
            "quoted_only_designators": list(scope.quoted_only_designators),
            "suggested_project_designators": suggestions,
            "scope": scope,
        }

    req_ref = requested_designator.strip()
    req_cf = req_ref.casefold()
    editable = list(scope.editable_designators)
    protected = list(scope.protected_designators)
    query_refs = list(scope.query_designators)
    quoted_only = list(scope.quoted_only_designators)
    all_instr = list(scope.all_instruction_designators)

    in_editable = any(r.casefold() == req_cf for r in editable)
    in_protected = any(r.casefold() == req_cf for r in protected)
    in_query = any(r.casefold() == req_cf for r in query_refs)
    in_quoted_only = any(r.casefold() == req_cf for r in quoted_only)
    in_all_instr = any(r.casefold() == req_cf for r in all_instr)

    suggestion_hint = (
        f"（当前工程中存在的同前缀候选器件：{'、'.join(suggestions)}；未经用户明确重新指定，禁止自动替换目标）"
        if suggestions
        else "（未经用户明确重新指定，禁止自动替换目标）"
    )

    # 1) 先判定修改计划权限（始终严格拦截：自相矛盾、缺失目标被替代、受保护器件、正文引用位号与未指定器件）
    allowed_for_edit = True
    edit_reason = None
    edit_msg = None

    if scope.conflicting_designators and any(r.casefold() == req_cf for r in scope.conflicting_designators):
        allowed_for_edit = False
        edit_reason = "conflicting_designator_constraint"
        edit_msg = (
            f"任务中同时要求修改器件 {req_ref} 又要求保持 {req_ref} 不变，约束互相矛盾；"
            "已安全停止，未生成修改计划，也未修改工程。"
        )
    elif missing_targets and not in_editable:
        allowed_for_edit = False
        missing_text = ", ".join(missing_targets)
        if in_protected:
            edit_reason = "missing_target_and_protected_designator_selected"
            edit_msg = (
                f"用户任务明确指向器件 {missing_text}，但当前工程中不存在 {missing_text}；"
                f"模型却选择了用户明确保护的器件 {req_ref}（保持不变/禁止修改），已阻止错误目标规划{suggestion_hint}。"
                "当前未生成修改计划，也未修改工程。"
            )
        elif in_quoted_only:
            edit_reason = "missing_target_and_quoted_designator_selected"
            edit_msg = (
                f"用户任务明确指向器件 {missing_text}，但当前工程中不存在 {missing_text}；"
                f"模型却选择了仅出现在说明正文中的器件 {req_ref}（正文引用不具备修改权限），已阻止错误目标规划{suggestion_hint}。"
                "当前未生成修改计划，也未修改工程。"
            )
        else:
            edit_reason = "missing_target_designator_substituted"
            edit_msg = (
                f"用户任务明确指向器件 {missing_text}，但当前工程中不存在器件 {missing_text}；"
                f"模型擅自选择了其他器件 {req_ref}，已阻止错误目标规划{suggestion_hint}。"
                "当前未生成修改计划，也未修改工程。"
            )
    elif in_protected:
        allowed_for_edit = False
        edit_reason = "protected_designator_selected"
        target_hint = f"用户任务明确指向修改器件 {', '.join(editable)}，" if editable else ""
        edit_msg = (
            f"{target_hint}器件 {req_ref} 已被用户明确列为受保护对象（保持不变/禁止修改），"
            f"禁止为受保护器件 {req_ref} 生成修改计划；已拦截，当前未修改工程。"
        )
    elif editable and not in_editable:
        allowed_for_edit = False
        edit_reason = "quoted_only_designator_selected" if in_quoted_only else "non_target_designator_selected"
        extra = "（该位号仅出现在说明正文或引用内容中，不具备修改权限）" if in_quoted_only else ""
        edit_msg = (
            f"用户任务明确指向修改器件 {', '.join(editable)}，但模型选择了非目标器件 {req_ref}{extra}，"
            "已阻止错误目标规划；当前未生成修改计划，也未修改工程。"
        )
    elif not editable and all_instr and not in_all_instr:
        allowed_for_edit = False
        edit_reason = "quoted_only_designator_selected" if in_quoted_only else "unmentioned_designator_selected"
        missing_hint = (
            f"（其中 {', '.join(scope.missing_instruction_designators)} 在当前工程中不存在）"
            if scope.missing_instruction_designators
            else ""
        )
        edit_msg = (
            f"用户任务明确指向器件 {', '.join(all_instr)}{missing_hint}，但模型请求了未指定的器件 {req_ref}，"
            "已阻止错误目标规划；当前未生成修改计划，也未修改工程。"
        )

    # 2) 再判定 find_component 只读查询权限：允许必要的只读查询（纯只读任务或显式查询对象），
    #    但对编辑任务中未要求查询的替代/受保护/错目标位号在查询入口即刻拦截。
    if req.readonly_query_only:
        allowed_query_set = query_refs or all_instr
        if allowed_query_set and not any(r.casefold() == req_cf for r in allowed_query_set):
            allowed_for_query = False
            query_reason = "readonly_unmentioned_designator"
            query_msg = (
                f"用户只读查询指向器件 {', '.join(allowed_query_set)}，但模型请求查找了未指定的器件 {req_ref}，已阻止错误查询。"
            )
        else:
            allowed_for_query = True
            query_reason = None
            query_msg = None
    else:
        if in_query or (scope.conflicting_designators and any(r.casefold() == req_cf for r in scope.conflicting_designators)):
            allowed_for_query = True
            query_reason = None
            query_msg = None
        else:
            allowed_for_query = allowed_for_edit
            query_reason = edit_reason
            query_msg = edit_msg

    return {
        "allowed_for_query": allowed_for_query,
        "allowed_for_edit": allowed_for_edit,
        "reason": edit_reason if not allowed_for_edit else query_reason,
        "query_reason": query_reason,
        "message": query_msg if not allowed_for_query else edit_msg,
        "edit_message": edit_msg,
        "editable_designators": editable,
        "existing_editable_designators": list(scope.existing_editable_designators),
        "missing_target_designators": missing_targets,
        "protected_designators": protected,
        "quoted_only_designators": quoted_only,
        "suggested_project_designators": suggestions,
        "scope": scope,
    }


def parse_user_requirement(user_task, *, project_designators=None):
    """阶段一：一次性结构化提取用户原始需求的约束、意图、条件、器件角色与目标文字规格。"""
    raw_text = (user_task or "").strip()
    block_text, block_start, block_end = _extract_standalone_block(raw_text)
    block_range = (block_start, block_end) if block_text is not None else None
    masked_ranges = (block_range,) if block_range is not None else ()
    spans = _extract_literal_spans(raw_text, masked_ranges=masked_ranges)

    # 先构建占位文本并提取前提条件（会先将用于条件比较的字面量打标为 condition_value）
    placeholder_text = _build_placeholder_text(raw_text, spans, block_range)
    precondition_spec = _extract_precondition(
        raw_text,
        placeholder_text,
        spans,
        project_designators=project_designators,
    )

    # 护栏匹配统一作用于“已屏蔽目标文字内容”的文本，避免目标文本内的“不要修改/确认/封装”误触发护栏
    stripped_text = _build_stripped_text(raw_text, spans, block_range, keep_short_designator=True)
    forbid_leading_space = bool(_FORBID_LEADING_SPACE_RE.search(stripped_text))
    user_deferred_decision = bool(_USER_DEFERRED_DECISION_RE.search(stripped_text))

    target_spec = _classify_spans_and_extract_target(
        raw_text,
        stripped_text,
        spans,
        block_text,
        forbid_leading_space=forbid_leading_space,
        user_deferred_decision=user_deferred_decision,
    )

    # 仅在明确标注为 meta_ref（如“器件‘<位号>’”）时保留引号内位号；说明正文/条件/禁止/举例引号内的位号一律屏蔽
    instruction_text = _build_stripped_text(raw_text, spans, block_range, meta_only_designator=True)

    pause_kind, pause_detail = _detect_pause_cancel_or_contradiction(instruction_text)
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
        target_text_spec=target_spec,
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


def _evaluate_precondition(pre, *, current_value=None, designator=None):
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


def assess_planning_readiness(req, *, edit_mode="append", current_value=None, designator=None, project_designators=None):
    """阶段二：结合已提取需求、器件角色、当前操作模式与真实工程原值，统一判定是否具备规划与自动纠正条件。

    凡返回 `ready=False` 的阻断条件，对自动纠正、直接工具提议和纠正后工具提议均具有一致阻断效力。
    """
    if isinstance(req, str):
        req = parse_user_requirement(req, project_designators=project_designators)

    # 1. 约束矛盾（含同一器件同时被要求修改与保持不变）
    if req.contradiction:
        return {
            "ready": False,
            "blocked": True,
            "hard_block_proposal": True,
            "status": STATUS_NEEDS_CLARIFICATION,
            "stop_reason": STOP_REASON_CONTRADICTORY_CONSTRAINTS,
            "detail": req.contradiction_detail,
            "message": default_stop_summary(STOP_REASON_CONTRADICTORY_CONSTRAINTS),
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

    # 5b. 器件角色与单器件修改范围校验（防止将缺失目标替代件、受保护器件、引用位号或非目标器件带入正式计划）
    if project_designators is not None:
        scope = analyze_designator_roles(req, project_designators)
        if scope.conflicting_designators:
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_NEEDS_CLARIFICATION,
                "stop_reason": STOP_REASON_CONTRADICTORY_CONSTRAINTS,
                "detail": f"designator_both_editable_and_protected:{','.join(scope.conflicting_designators)}",
                "message": (
                    f"任务中对器件 {', '.join(scope.conflicting_designators)} 同时提出了修改与保持不变的矛盾要求；"
                    "已安全停止，未生成修改计划，也未修改工程。"
                ),
            }
        if len(scope.editable_designators) > 1:
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_OUT_OF_SCOPE,
                "stop_reason": STOP_REASON_UNSUPPORTED_HARDWARE_TASK,
                "detail": f"multiple_editable_designators:{','.join(scope.editable_designators)}",
                "message": (
                    f"任务同时要求修改多个器件（{', '.join(scope.editable_designators)}），"
                    "当前仅支持单板单页原理图单个器件的 Description 说明修改；请一次指定一个目标器件，当前未修改工程。"
                ),
            }
        if designator:
            access = evaluate_designator_access(req, designator, project_designators)
            if not access["allowed_for_edit"]:
                return {
                    "ready": False,
                    "blocked": True,
                    "hard_block_proposal": True,
                    "status": STATUS_PLAN_NOT_GENERATED,
                    "stop_reason": STOP_REASON_TARGET_DESIGNATOR_MISMATCH,
                    "detail": access["reason"] or "target_designator_not_editable",
                    "message": access["edit_message"] or default_stop_summary(STOP_REASON_TARGET_DESIGNATOR_MISMATCH),
                    "designator_check": {
                        "requested_designator": designator,
                        "expected_designators": access["editable_designators"],
                        "missing_target_designators": access["missing_target_designators"],
                        "protected_designators": access["protected_designators"],
                        "quoted_only_designators": access["quoted_only_designators"],
                        "suggested_project_designators": access["suggested_project_designators"],
                        "reason": access["reason"],
                    },
                }

    # 6. 工程前提条件校验（包含不可靠条件澄清、跨器件前提澄清，以及依赖真实 current_value 的精确旧值/空值比对）
    pre_result = _evaluate_precondition(
        req.precondition_spec,
        current_value=current_value,
        designator=designator,
    )
    if pre_result is not None:
        return pre_result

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
        }

    return {
        "ready": True,
        "blocked": False,
        "hard_block_proposal": False,
        "status": None,
        "stop_reason": None,
        "detail": None,
        "message": None,
    }


def analyze_user_task_guards(user_task, *, current_value=None, edit_mode="append", designator=None, project_designators=None):
    """兼容接口：返回用户任务在给定模式、器件与原值下的护栏判定结果。"""
    req = parse_user_requirement(user_task, project_designators=project_designators)
    return assess_planning_readiness(
        req,
        edit_mode=edit_mode,
        current_value=current_value,
        designator=designator,
        project_designators=project_designators,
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


def validate_proposal_against_requirement(
    *,
    requirement,
    edit_mode,
    current_value,
    designator=None,
    project_designators=None,
    proposed_suffix=None,
    proposed_new_value=None,
):
    """阶段三 B：统一校验模型实际提议（直接提议与纠正后提议共用同一入口）。

    校验顺序：
    1. 第一层需求充分性与阻断护栏（受保护/错目标器件、精确前提条件、模式冲突、暂停、只读、越界、缺目标文字、选项歧义）；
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
            }

    # P5：明确唯一目标文字的严格逐字比对（绝不静默 strip/大小写折叠/标点转换）
    spec = req.target_text_spec
    if spec.status == "EXACT" and spec.accepted_values:
        if edit_mode == "append":
            actual_piece = proposed_suffix
        elif req.requested_edit_style == "append" and isinstance(current_value, str) and isinstance(proposed_new_value, str):
            actual_piece = proposed_new_value[len(current_value) :]
        else:
            actual_piece = proposed_new_value

        if actual_piece not in spec.accepted_values:
            expected_display = spec.value if spec.value is not None else spec.accepted_values[0]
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
            }

    return {
        "ok": True,
        "status": None,
        "stop_reason": None,
        "detail": None,
        "message": None,
        "expected_text": spec.value if spec.status == "EXACT" else None,
        "actual_text": proposed_suffix if edit_mode == "append" else proposed_new_value,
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
