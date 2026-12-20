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
_CONDITIONAL_PREFIX_RE = re.compile(r"^(?:\d+[.、)）]\s*)?(?:如果|若|若是|假如|倘若|要是|当|仅当|一旦|遇到|如发现)")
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

# 5) 工程状态前提条件
_COND_REQUIRE_EMPTY_RE = re.compile(
    r"(?:(?:如果|若|仅当|只有在|当).{0,32}(?:为空|是空的|确实为空|为空字符串|空白|没有内容|暂无内容)|"
    r"(?:已有非空内容|已有内容|不为空|非空).{0,20}(?:先?停止|不要覆盖|不覆盖|勿覆盖|取消|终止))"
)
_COND_REQUIRE_NONEMPTY_RE = re.compile(
    r"(?:如果|若|仅当|只有在|当).{0,32}(?:非空|不为空|已有非空内容|已有说明|不为空字符串)"
    r".{0,18}(?:才|再|就|则)?.{0,10}(?:追加|修改|更新|替换|生成)"
)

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
_CONDITION_LEFT_RE = re.compile(r"(?:等于|为|是|包含|不是|不为)\s*$")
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
class UserRequirement:
    raw_text: str
    stripped_text: str
    spans: list[LiteralSpan] = field(default_factory=list)
    block_text: str | None = None
    pause_or_cancel: bool = False
    pause_detail: str | None = None
    contradiction: bool = False
    contradiction_detail: str | None = None
    out_of_scope: bool = False
    out_of_scope_detail: str | None = None
    chat_approval_only: bool = False
    chat_approval_detail: str | None = None
    readonly_query_only: bool = False
    precondition: str | None = None  # "require_empty" | "require_nonempty" | None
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


def _build_stripped_text(text, spans, block_range, *, keep_short_designator=False):
    """屏蔽已提取的字面量与目标正文段落，防止目标文字内部的“不要修改/确认/封装”等词误触发护栏。"""
    pieces = []
    masked = []
    if block_range is not None:
        masked.append((block_range[0], block_range[1], " "))
    for sp in spans:
        if keep_short_designator and sp.kind == "quote" and _BARE_DESIGNATOR_RE.match(sp.inner.strip()):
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


def _classify_spans_and_extract_target(text, stripped_text, spans, block_text, *, forbid_leading_space, user_deferred_decision):
    """统一区分原值、目标值、禁止写入值、举例、元引用、待选多选项与缺失文案。"""
    # 1. 若用户明确表示尚未选好/等我决定，且无独立定稿段落，直接判为未决选择歧义
    #    同时扫描所有由“或/还是/或者”直接相连的字面量对（位于引号外）
    choice_indices = set()
    for idx in range(len(spans) - 1):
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
            options=tuple(sp.inner for sp in spans if sp.kind in ("quote", "fence")),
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

        # 3f. 条件判断中的比较值（如“如果当前说明为‘旧值’”，且右侧并非赋值）
        clause_start = max(
            text.rfind("\n", 0, sp.start),
            text.rfind("。", 0, sp.start),
            text.rfind("，", 0, sp.start),
            text.rfind(",", 0, sp.start),
        ) + 1
        cur_clause_prefix = text[clause_start : sp.start].strip()
        if _CONDITIONAL_PREFIX_RE.search(cur_clause_prefix) and _CONDITION_LEFT_RE.search(left_ctx):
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
    has_no_change_desc = False
    has_wait_confirm = bool(_WAIT_FOR_CONFIRM_EXEC_RE.search(stripped_text))
    has_affirmative_plan = False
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
        if _NO_CHANGE_CONFLICT_RE.search(clause):
            has_no_change_desc = True
        if _AFFIRMATIVE_PLAN_IMPERATIVE_RE.search(clause):
            has_affirmative_plan = True
        if _CONCRETE_EDIT_DIRECTIVE_RE.search(clause) and not _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            has_affirmative_desc_edit = True

    if has_prohibit_plan and (has_affirmative_plan or (_CONTRAST_CONJUNCTION_RE.search(stripped_text) and has_affirmative_desc_edit)):
        return "contradiction", "prohibit_plan_conflicts_with_plan_request"
    if has_no_change_desc and has_affirmative_desc_edit:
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
        if _CONDITIONAL_PREFIX_RE.search(clause):
            # 条件句中如“如果为空请首次填写”已在 has_initial_fill 体现；不要把“如果非空不要覆盖”当替换
            continue
        if re.search(r"(?:不要保留原|不保留原)", clause):
            has_strong_replace = True
            continue
        if _NEGATED_SCOPE_PREFIX_RE.search(clause[:10]):
            continue
        if _EXPLICIT_REPLACE_STRONG_RE.search(clause):
            has_strong_replace = True
        if _EXPLICIT_APPEND_STYLE_RE.search(clause):
            has_append = True
        if _EXPLICIT_REPLACE_SOFT_RE.search(clause):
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


def parse_user_requirement(user_task):
    """阶段一：一次性结构化提取用户原始需求的约束、意图、条件与目标文字规格。"""
    raw_text = (user_task or "").strip()
    block_text, block_start, block_end = _extract_standalone_block(raw_text)
    block_range = (block_start, block_end) if block_text is not None else None
    masked_ranges = (block_range,) if block_range is not None else ()
    spans = _extract_literal_spans(raw_text, masked_ranges=masked_ranges)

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

    pause_kind, pause_detail = _detect_pause_cancel_or_contradiction(stripped_text)
    out_of_scope, scope_detail = _detect_out_of_scope_hardware_edit(stripped_text)
    chat_approval, approval_detail = _detect_chat_approval_without_spec(
        stripped_text,
        has_target_text=(target_spec.status == "EXACT"),
    )
    readonly_only = _detect_readonly_query_only(stripped_text)

    precondition = None
    if _COND_REQUIRE_EMPTY_RE.search(stripped_text):
        precondition = "require_empty"
    elif _COND_REQUIRE_NONEMPTY_RE.search(stripped_text):
        precondition = "require_nonempty"

    requested_style = _detect_requested_edit_style(stripped_text)
    has_vague = bool(_VAGUE_MODIFIER_RE.search(stripped_text))

    return UserRequirement(
        raw_text=raw_text,
        stripped_text=stripped_text,
        spans=spans,
        block_text=block_text,
        pause_or_cancel=(pause_kind == "pause"),
        pause_detail=pause_detail if pause_kind == "pause" else None,
        contradiction=(pause_kind == "contradiction"),
        contradiction_detail=pause_detail if pause_kind == "contradiction" else None,
        out_of_scope=out_of_scope,
        out_of_scope_detail=scope_detail,
        chat_approval_only=chat_approval,
        chat_approval_detail=approval_detail,
        readonly_query_only=readonly_only,
        precondition=precondition,
        requested_edit_style=requested_style,
        has_vague_modifier=has_vague,
        user_deferred_decision=user_deferred_decision,
        forbid_leading_space=forbid_leading_space,
        target_text_spec=target_spec,
    )


def assess_planning_readiness(req, *, edit_mode="append", current_value=None, designator=None):
    """阶段二：结合已提取需求、当前操作模式与真实工程原值，统一判定是否具备规划与自动纠正条件。

    凡返回 `ready=False` 的阻断条件，对自动纠正、直接工具提议和纠正后工具提议均具有一致阻断效力。
    """
    if isinstance(req, str):
        req = parse_user_requirement(req)

    # 1. 约束矛盾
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

    # 6. 工程前提条件未满足（依赖真实读取到的 current_value）
    if current_value is not None:
        if req.precondition == "require_empty" and current_value != "":
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_CONDITION_NOT_MET,
                "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
                "detail": "condition_requires_empty_description_but_current_is_nonempty",
                "message": default_stop_summary(STOP_REASON_USER_CONDITION_NOT_MET),
            }
        if req.precondition == "require_nonempty" and current_value == "":
            return {
                "ready": False,
                "blocked": True,
                "hard_block_proposal": True,
                "status": STATUS_CONDITION_NOT_MET,
                "stop_reason": STOP_REASON_USER_CONDITION_NOT_MET,
                "detail": "condition_requires_nonempty_description_but_current_is_empty",
                "message": default_stop_summary(STOP_REASON_USER_CONDITION_NOT_MET),
            }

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


def analyze_user_task_guards(user_task, *, current_value=None, edit_mode="append"):
    """兼容接口：返回用户任务在给定模式与原值下的护栏判定结果。"""
    req = parse_user_requirement(user_task)
    return assess_planning_readiness(req, edit_mode=edit_mode, current_value=current_value)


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


def extract_mentioned_project_designators(user_task, project_designators):
    """从用户原始任务中提取明确提及的、存在于当前工程中的器件位号（排除长引号及正文段内部）。"""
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

    req = parse_user_requirement(user_task)
    mentioned = _scan(req.stripped_text)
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
    requirement=None,
    correction_count=0,
    max_corrections=1,
    has_budget_for_followup=True,
    queries_verified=False,
):
    """阶段三 A：综合评估模型纯文本回复，坚持「需求充分性 & 真实歧义 > 提前确认纠正」优先级。"""
    req = requirement if isinstance(requirement, UserRequirement) else parse_user_requirement(user_task)
    reply = (assistant_content or "").strip()
    readiness = assess_planning_readiness(req, edit_mode=edit_mode, current_value=current_value, designator=designator)

    # 1. 第一层需求充分性与安全护栏不通过时，任何阶段严禁触发自动纠正（统一覆盖 P1/P2/P3/P4 及暂停/只读/条件/越界）。
    if not readiness["ready"]:
        return {
            "action": "stop",
            "status": readiness["status"],
            "stop_reason": readiness["stop_reason"],
            "trigger_reason": None,
            "skipped_reason": f"readiness_blocked:{readiness['detail']}",
            "stop_summary": readiness["message"] or default_stop_summary(readiness["stop_reason"]),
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
    proposed_suffix=None,
    proposed_new_value=None,
):
    """阶段三 B：统一校验模型实际提议（直接提议与纠正后提议共用同一入口）。

    校验顺序：
    1. 第一层需求充分性与阻断护栏（模式冲突、暂停、只读、条件未满足、越界、缺目标文字、选项歧义）；
    2. 替换模式下若用户明确要求保留原文并追加，核验模型未删改原文；
    3. 核验模型提议文本与用户明确指定的目标文字逐字一致（禁止静默 strip/大小写折叠/标点替换）。
    """
    req = requirement if isinstance(requirement, UserRequirement) else parse_user_requirement(requirement)
    readiness = assess_planning_readiness(req, edit_mode=edit_mode, current_value=current_value, designator=designator)
    if not readiness["ready"]:
        return {
            "ok": False,
            "status": readiness["status"],
            "stop_reason": readiness["stop_reason"],
            "detail": readiness["detail"],
            "message": readiness["message"] or default_stop_summary(readiness["stop_reason"]),
            "expected_text": None,
            "actual_text": proposed_suffix if edit_mode == "append" else proposed_new_value,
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
