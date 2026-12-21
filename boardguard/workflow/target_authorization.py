"""BoardGuard 桌面单器件修改目标身份校验与显式授权模块。

职责边界：
1. 通用位号与属性表达式提取（支持 `<位号>.Description` 等属性引用、真实含点号/连字符位号、大小写规范化与指令区自定义对象标识，同时避免误伤型号/料号/版本/封装/电气单位）；
2. 明确区分「只读查询权限」与「正式修改授权权限」；
3. 对正式修改计划实行默认拒绝（Default-Deny）：只有当用户要求中存在唯一、无冲突、非保护且在当前工程唯一匹配的目标器件，并与模型所选对象及查询身份一致时，才授予修改权限；
4. 生成可持久化审计证据，供 `designator_check`、规划摘要与模型往返记录复用。

本模块不依赖特定模型厂商，也不包含 Description 专属文案拼接逻辑，后续可扩展至换料、原理图与 PCB 操作授权。
"""

import re

# 7 种显式目标授权状态（供审计证据、护栏判定与未来交互追问复用）
AUTH_STATUS_AUTHORIZED = "AUTHORIZED"
AUTH_STATUS_TARGET_MISSING = "TARGET_MISSING"
AUTH_STATUS_TARGET_UNSPECIFIED = "TARGET_UNSPECIFIED"
AUTH_STATUS_MULTIPLE_TARGETS = "MULTIPLE_TARGETS"
AUTH_STATUS_CONFLICT_WITH_PROTECTION = "CONFLICT_WITH_PROTECTION"
AUTH_STATUS_TARGET_MISMATCH = "TARGET_MISMATCH"
AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY = "AMBIGUOUS_PROJECT_IDENTITY"

# 常见 EDA 器件属性后缀（允许紧跟在 `<位号>.` 之后，且不破坏真实含点号位号如 `U1.1`）
KNOWN_ATTRIBUTE_SUFFIXES = (
    "Description",
    "Value",
    "Footprint",
    "MPN",
    "Comment",
    "Name",
    "Manufacturer",
    "Supplier",
    "Package",
    "PartNumber",
    "LCSC",
    "Designator",
    "说明",
    "备注",
    "属性",
)
_ATTR_SUFFIX_ALT = "|".join(re.escape(item) for item in KNOWN_ATTRIBUTE_SUFFIXES)
_ATTR_AWARE_RIGHT_BOUND = rf"(?![A-Za-z0-9_-]|\.(?!{_ATTR_SUFFIX_ALT}(?![A-Za-z0-9_])))"

# 显式标明“位号/器件/元件”的缺失目标位号（支持常规与自定义字母数字位号，允许后接 `.Description`）
_EXPLICIT_LABELLED_REF_RE = re.compile(
    rf"(?:位号|器件位号|元件位号|器件|元件)(?:为|是|[：:])?\s*([A-Za-z][A-Za-z0-9_-]{{0,15}}){_ATTR_AWARE_RIGHT_BOUND}"
)

# 指令正文（引号外）中裸写的常见 EDA 器件位号，允许后接 `.Description` 等属性名
_STANDARD_REF_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?:"
    r"(?:IC|SW|TP|FB|CN|JP|RN|RV|VR|ZD|CR|BT|BZ|LS|MK|SP|NT|MH|FD|"
    r"LED|CON|BAT|ANT|TVS|ESD|OSC|PWR|REG|KEY|BTN|USB|XTAL|FUSE|CONN|TEST)"
    r"(?:0|[1-9]\d{0,3})"
    r"|(?:U|Q|D)(?:0|[1-9]\d{0,3})[A-Da-d]?"
    r"|(?:R|C|L|J|F|K|Y|T|S|X|Z|B|H|M)(?:0|[1-9]\d{0,3})"
    r")"
    + _ATTR_AWARE_RIGHT_BOUND,
    re.IGNORECASE,
)

# 指令正文（引号外）中裸写的非标准自定义字母数字对象标识（例如 FOO98、MOD12、DEV03）
_CUSTOM_ALNUM_REF_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"([A-Za-z]{2,12}\d{1,5}[A-Za-z]?)"
    + _ATTR_AWARE_RIGHT_BOUND
)

# 非位号左语境（型号/料号/编号/版本/封装等）
_NON_DESIGNATOR_LEFT_RE = re.compile(
    r"(?:型号|料号|采购号|采购料号|立创编号|立创料号|商品编号|供应商编号|"
    r"物料编码|编码|记录编号|编号|批次号?|版本号?|版本|封装|MPN|BOM|LCSC|SKU|P/N|PN)\s*(?:为|是|[：:=])?\s*$",
    re.IGNORECASE,
)

# 非位号右语境（仅对裸写自定义字母数字标识生效，避免把“ESP32 模块/芯片/封装/系列”误当器件位号）
_NON_DESIGNATOR_RIGHT_RE = re.compile(
    r"^\s*(?:模块|芯片|封装|协议|版本|系列|核心板|开发板|传感器|规格|料号|型号|标准|接口|总线|规范|固件)",
    re.IGNORECASE,
)

# 排除常见封装、电介质、协议、文件格式、版本与系统标识，避免误判为自定义器件位号
_NON_DESIGNATOR_CUSTOM_TOKEN_RE = re.compile(
    r"^(?:"
    r"X[5678][RSTM]|C0G|NP0|Y5V|Z5U|"
    r"I2C|I2S|SPI\d?|UART\d?|USART\d?|CAN\d?|PWM\d?|ADC\d?|DAC\d?|GPIO\d?|SWD\d?|JTAG\d?|"
    r"USB[1234]?|HDMI\d?|DP\d?|PCIE\d?|DDR\d?|LPDDR\d?|"
    r"SOT\d+|SOP\d+|SSOP\d+|TSSOP\d+|MSOP\d+|SOIC\d+|QFN\d+|QFP\d+|LQFP\d+|TQFP\d+|"
    r"BGA\d+|FBGA\d+|DIP\d+|PDIP\d+|DFN\d+|LGA\d+|SOD\d+|TO\d+|DO\d+|SMD\d+|WLCSP\d+|"
    r"REV\d+[A-Z]?|VER\d+[A-Z]?|EPRJ\d+|ESCH\d+|EPCB\d+|EPAN\d+|UTF\d+|SHA\d+|WIN\d+|HTTP\d?|HTTPS\d?|"
    r"PCB\d+|SCH\d+|BOM\d*|DRC\d*|ERC\d*|MPN\d*|SKU\d*|"
    r"PHASE\d+|STEP\d+|STAGE\d+|PART\d+|ITEM\d+|CASE\d+|TEST\d+|RULE\d+|PLAN\d+|TASK\d+"
    r")$",
    re.IGNORECASE,
)

_REF_PREFIX_SPLIT_RE = re.compile(r"^([A-Za-z]+)(\d+)([A-Za-z]*)$")
_CHOICE_BETWEEN_TARGETS_RE = re.compile(r"(?:或者|或|还是|二选一|三选一|选哪(?:个|一个)|哪一个|哪个)")


def _build_known_maps(project_designators):
    known = [str(ref).strip() for ref in (project_designators or []) if isinstance(ref, str) and str(ref).strip()]
    unique_known = list(dict.fromkeys(known))
    by_cf = {}
    for ref in unique_known:
        by_cf.setdefault(ref.casefold(), []).append(ref)
    return unique_known, by_cf


def _has_duplicate_in_project(ref_str, project_designators, project_designator_counts=None):
    """检查给定目标位号在工程中是否存在重复定义或大小写碰撞。"""
    if not ref_str:
        return False, None
    unique_known, by_cf = _build_known_maps(project_designators)
    cf = ref_str.casefold()
    case_variants = by_cf.get(cf, [])
    if len(case_variants) > 1 and ref_str not in case_variants:
        return True, f"case_collision:{','.join(case_variants)}"
    if isinstance(project_designator_counts, dict):
        exact_count = project_designator_counts.get(ref_str)
        if isinstance(exact_count, int) and exact_count > 1:
            return True, f"duplicate_designator:{ref_str}({exact_count})"
        for variant in case_variants:
            cnt = project_designator_counts.get(variant, 0)
            if isinstance(cnt, int) and cnt > 1:
                return True, f"duplicate_designator:{variant}({cnt})"
    # 兼容直接传入未去重列表的场景
    if isinstance(project_designators, (list, tuple)):
        exact_occ = sum(1 for item in project_designators if isinstance(item, str) and item.strip() == ref_str)
        if exact_occ > 1:
            return True, f"duplicate_designator:{ref_str}({exact_occ})"
    return False, None


def find_all_refs_in_text(text, project_designators=None):
    """同时提取工程中实际存在的位号与用户明确写出但工程中不存在的对象标识。

    返回非重叠的 `(start, end, ref_text, exists_in_project)` 列表：
    1. 优先匹配工程中实际存在的位号（按长度降序，支持 `<位号>.Description` 等属性表达与真实含点号/连字符位号）；
    2. 匹配显式“位号/器件/元件”引导的缺失对象；
    3. 匹配指令文本中裸写的标准 EDA 器件位号（允许后接 `.Description`）；
    4. 匹配指令文本中裸写的自定义字母数字对象标识（如 `FOO98`），排除封装/电介质/协议/版本/料号前缀。
    """
    if not text:
        return []
    unique_known, by_cf = _build_known_maps(project_designators)

    hits = []
    occupied = []

    def _overlaps(s, e):
        return any(not (e <= os_ or s >= oe_) for os_, oe_ in occupied)

    def _resolve_known(token):
        variants = by_cf.get(token.casefold(), [])
        if not variants:
            return None
        if token in variants:
            return token
        if len(variants) == 1:
            return variants[0]
        return token

    # 1) 优先匹配工程中实际存在的位号（按长度降序避免前缀截断，例如 U1.1 优先于 U1）
    for ref in sorted(unique_known, key=len, reverse=True):
        if "-" in ref or "." in ref:
            left_bound = r"(?<![A-Za-z0-9_])"
            right_bound = _ATTR_AWARE_RIGHT_BOUND
        else:
            left_bound = r"(?<![A-Za-z0-9_.-])"
            right_bound = _ATTR_AWARE_RIGHT_BOUND
        pat = re.compile(rf"{left_bound}{re.escape(ref)}{right_bound}", re.IGNORECASE)
        for m in pat.finditer(text):
            s, e = m.span()
            if _overlaps(s, e):
                continue
            occupied.append((s, e))
            resolved = _resolve_known(m.group(0))
            hits.append((s, e, resolved or ref, True))

    # 2) 匹配带“位号/器件/元件”显式前缀的缺失对象（要求含数字或命中工程位号，避免误吸普通英文词）
    for m in _EXPLICIT_LABELLED_REF_RE.finditer(text):
        token = m.group(1)
        s, e = m.span(1)
        if _overlaps(s, e):
            continue
        resolved = _resolve_known(token)
        if resolved is not None:
            occupied.append((s, e))
            hits.append((s, e, resolved, True))
            continue
        if not any(ch.isdigit() for ch in token):
            continue
        occupied.append((s, e))
        hits.append((s, e, token, False))

    # 3) 匹配指令文本中裸写的标准 EDA 器件位号，允许后接 `.Description` 等属性名
    for m in _STANDARD_REF_TOKEN_RE.finditer(text):
        token = m.group(0)
        s, e = m.span()
        if _overlaps(s, e):
            continue
        left_ctx = text[max(0, s - 16) : s]
        if _NON_DESIGNATOR_LEFT_RE.search(left_ctx):
            continue
        resolved = _resolve_known(token)
        if resolved is not None:
            occupied.append((s, e))
            hits.append((s, e, resolved, True))
            continue
        occupied.append((s, e))
        hits.append((s, e, token, False))

    # 4) 匹配指令文本（引号外）中裸写的非标准自定义字母数字对象标识（如 FOO98）
    for m in _CUSTOM_ALNUM_REF_TOKEN_RE.finditer(text):
        token = m.group(1)
        s, e = m.span(1)
        if _overlaps(s, e):
            continue
        left_ctx = text[max(0, s - 16) : s]
        if _NON_DESIGNATOR_LEFT_RE.search(left_ctx):
            continue
        right_ctx = text[e : min(len(text), e + 12)]
        if _NON_DESIGNATOR_RIGHT_RE.search(right_ctx):
            continue
        if _NON_DESIGNATOR_CUSTOM_TOKEN_RE.match(token):
            continue
        resolved = _resolve_known(token)
        if resolved is not None:
            occupied.append((s, e))
            hits.append((s, e, resolved, True))
            continue
        occupied.append((s, e))
        hits.append((s, e, token, False))

    hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    return hits


def suggest_project_designators(missing_refs, project_designators, *, limit=6):
    """从当前工程真实位号清单中筛选同前缀候选器件，仅供提示参考，绝不自动替换。"""
    unique_known, _ = _build_known_maps(project_designators)
    if not unique_known or not missing_refs:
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
    for ref in unique_known:
        m = _REF_PREFIX_SPLIT_RE.match(ref)
        if m and m.group(1).casefold() in prefixes:
            matched.append(ref)
    matched.sort(key=_nat_key)
    return matched[:limit]


def _is_ambiguous_target_choice(instruction_text, editable_designators):
    """区分「两个候选器件未选定（歧义澄清）」与「同时修改多个器件（超出单器件范围）」。"""
    if not instruction_text or len(editable_designators) < 2:
        return False
    return bool(_CHOICE_BETWEEN_TARGETS_RE.search(instruction_text))


def authorize_target_action(
    *,
    scope,
    instruction_text="",
    readonly_query_only=False,
    requested_designator=None,
    project_designators=None,
    project_designator_counts=None,
    queried_designator=None,
    proposed_designator=None,
    identity_mismatch_detail=None,
):
    """统一目标授权判定（修改权限严格默认拒绝，查询权限与修改权限显式解耦）。

    返回字段同时兼容既有 `evaluate_designator_access` 契约，并补充结构化审计记录 `audit_record`。
    """
    unique_known, _ = _build_known_maps(project_designators)
    req_ref = requested_designator.strip() if isinstance(requested_designator, str) and requested_designator.strip() else None
    req_cf = req_ref.casefold() if req_ref else None

    editable = list(scope.editable_designators)
    existing_editable = list(scope.existing_editable_designators)
    missing_targets = list(scope.missing_editable_designators)
    protected = list(scope.protected_designators)
    query_refs = list(scope.query_designators)
    quoted_only = list(scope.quoted_only_designators)
    all_instr = list(scope.all_instruction_designators)
    conflicting = list(scope.conflicting_designators)
    missing_instr = list(scope.missing_instruction_designators)

    suggestions = suggest_project_designators(missing_targets or missing_instr, unique_known)
    suggestion_hint = (
        f"（当前工程中存在的同前缀候选器件：{'、'.join(suggestions)}；未经用户明确重新指定，禁止自动替换目标）"
        if suggestions
        else "（未经用户明确重新指定，禁止自动替换目标）"
    )

    in_editable = bool(req_cf and any(r.casefold() == req_cf for r in editable))
    in_existing_editable = bool(req_cf and any(r.casefold() == req_cf for r in existing_editable))
    in_protected = bool(req_cf and any(r.casefold() == req_cf for r in protected))
    in_query = bool(req_cf and any(r.casefold() == req_cf for r in query_refs))
    in_quoted_only = bool(req_cf and any(r.casefold() == req_cf for r in quoted_only))
    in_all_instr = bool(req_cf and any(r.casefold() == req_cf for r in all_instr))

    # 默认拒绝修改权限：只有全部正面授权条件成立时才置为 True
    auth_status = AUTH_STATUS_TARGET_UNSPECIFIED
    authorized_target = None
    allowed_for_edit = False
    edit_reason = None
    edit_msg = None
    recommended_status = "NEEDS_CLARIFICATION"
    recommended_stop_reason = "TARGET_NOT_AUTHORIZED"

    # 1) 修改与保护冲突（同一器件既要求修改又要求保持不变）
    if conflicting:
        auth_status = AUTH_STATUS_CONFLICT_WITH_PROTECTION
        edit_reason = "conflicting_designator_constraint"
        recommended_status = "NEEDS_CLARIFICATION"
        recommended_stop_reason = "CONTRADICTORY_CONSTRAINTS"
        conflict_text = ", ".join(conflicting)
        edit_msg = (
            f"任务中对器件 {conflict_text} 同时提出了修改与保持不变的矛盾要求；"
            "已安全停止，未生成修改计划，也未修改工程。"
        )
    # 2) 多目标修改或多候选未决
    elif len(editable) > 1:
        auth_status = AUTH_STATUS_MULTIPLE_TARGETS
        if _is_ambiguous_target_choice(instruction_text, editable):
            edit_reason = "ambiguous_multiple_target_candidates"
            recommended_status = "NEEDS_CLARIFICATION"
            recommended_stop_reason = "AMBIGUOUS_USER_CHOICE"
            edit_msg = (
                f"任务中给出了多个候选器件（{', '.join(editable)}），尚未明确最终要修改哪一个器件；"
                "请明确指定唯一目标器件后重试，当前未生成修改计划，也未修改工程。"
            )
        else:
            edit_reason = f"multiple_editable_designators:{','.join(editable)}"
            recommended_status = "OUT_OF_SCOPE"
            recommended_stop_reason = "UNSUPPORTED_HARDWARE_TASK"
            edit_msg = (
                f"任务同时要求修改多个器件（{', '.join(editable)}），"
                "当前仅支持单板单页原理图单个器件的 Description 说明修改；请一次指定一个目标器件，当前未修改工程。"
            )
    # 3) 用户明确指定目标但工程中不存在（含 C901、C901.Description、FOO98 等）
    elif missing_targets:
        auth_status = AUTH_STATUS_TARGET_MISSING
        missing_text = ", ".join(missing_targets)
        recommended_status = "PLAN_NOT_GENERATED"
        recommended_stop_reason = "TARGET_DESIGNATOR_MISMATCH"
        if req_ref and not in_editable:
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
        else:
            edit_reason = "missing_target_designator_in_project"
            recommended_status = "NEEDS_CLARIFICATION"
            edit_msg = (
                f"用户任务明确指向器件 {missing_text}，但当前工程中不存在该器件{suggestion_hint}。"
                "当前未生成修改计划，也未修改工程。"
            )
    # 4) 模型命中受保护对象
    elif in_protected:
        auth_status = AUTH_STATUS_CONFLICT_WITH_PROTECTION
        edit_reason = "protected_designator_selected"
        recommended_status = "PLAN_NOT_GENERATED"
        recommended_stop_reason = "TARGET_DESIGNATOR_MISMATCH"
        target_hint = f"用户任务明确指向修改器件 {', '.join(editable)}，" if editable else ""
        edit_msg = (
            f"{target_hint}器件 {req_ref} 已被用户明确列为受保护对象（保持不变/禁止修改），"
            f"禁止为受保护器件 {req_ref} 生成修改计划；已拦截，当前未修改工程。"
        )
    # 5) 存在唯一工程内可编辑目标
    elif len(existing_editable) == 1:
        sole_target = existing_editable[0]
        is_dup, dup_detail = _has_duplicate_in_project(
            sole_target, project_designators, project_designator_counts
        )
        if is_dup:
            auth_status = AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY
            edit_reason = dup_detail or "ambiguous_project_designator"
            recommended_status = "NEEDS_CLARIFICATION"
            recommended_stop_reason = "TARGET_NOT_AUTHORIZED"
            edit_msg = (
                f"工程中位号 {sole_target} 不唯一或存在大小写冲突（{dup_detail}），无法确认唯一修改对象；"
                "已安全停止，未生成修改计划，也未修改工程。"
            )
        elif identity_mismatch_detail:
            auth_status = AUTH_STATUS_TARGET_MISMATCH
            edit_reason = f"identity_mismatch:{identity_mismatch_detail}"
            recommended_status = "PLAN_NOT_GENERATED"
            recommended_stop_reason = "TARGET_DESIGNATOR_MISMATCH"
            edit_msg = (
                f"查询结果与拟修改目标 {sole_target} 的工程内部身份不一致（{identity_mismatch_detail}），"
                "已拒绝生成修改计划；当前未修改工程。"
            )
        elif req_ref is None or in_existing_editable:
            # 唯一允许授予修改权限的正面路径
            auth_status = AUTH_STATUS_AUTHORIZED
            authorized_target = sole_target
            allowed_for_edit = True
            edit_reason = None
            edit_msg = None
            recommended_status = None
            recommended_stop_reason = None
        else:
            auth_status = AUTH_STATUS_TARGET_MISMATCH
            edit_reason = "quoted_only_designator_selected" if in_quoted_only else "non_target_designator_selected"
            recommended_status = "PLAN_NOT_GENERATED"
            recommended_stop_reason = "TARGET_DESIGNATOR_MISMATCH"
            extra = "（该位号仅出现在说明正文或引用内容中，不具备修改权限）" if in_quoted_only else ""
            edit_msg = (
                f"用户任务明确指向修改器件 {sole_target}，但模型选择了非目标器件 {req_ref}{extra}，"
                "已阻止错误目标规划；当前未生成修改计划，也未修改工程。"
            )
    # 6) 无可编辑目标，但指令中提到了其他明确器件而模型请求了无关器件
    elif not editable and all_instr and req_ref and not in_all_instr:
        auth_status = AUTH_STATUS_TARGET_MISMATCH
        edit_reason = "quoted_only_designator_selected" if in_quoted_only else "unmentioned_designator_selected"
        recommended_status = "PLAN_NOT_GENERATED"
        recommended_stop_reason = "TARGET_DESIGNATOR_MISMATCH"
        missing_hint = (
            f"（其中 {', '.join(missing_instr)} 在当前工程中不存在）" if missing_instr else ""
        )
        edit_msg = (
            f"用户任务明确指向器件 {', '.join(all_instr)}{missing_hint}，但模型请求了未指定的器件 {req_ref}，"
            "已阻止错误目标规划；当前未生成修改计划，也未修改工程。"
        )
    # 7) 默认拒绝：用户未明确指定足以唯一确定修改对象的目标（禁止将模型猜测作为授权依据）
    else:
        auth_status = AUTH_STATUS_TARGET_UNSPECIFIED
        edit_reason = (
            "quoted_only_designator_without_target"
            if in_quoted_only
            else ("unresolved_target_model_guessed_designator" if req_ref else "no_authorized_target_specified")
        )
        recommended_status = "NEEDS_CLARIFICATION"
        recommended_stop_reason = "TARGET_NOT_AUTHORIZED"
        if req_ref:
            edit_msg = (
                f"当前任务未明确指定唯一的待修改器件位号，不能依据模型自行选择的器件 {req_ref} 生成正式修改计划；"
                "请明确写出需要修改的器件位号后重试，当前未修改工程。"
            )
        else:
            edit_msg = (
                "当前任务未明确指定唯一的待修改器件位号，无法确认本次修改授权对象；"
                "请明确写出需要修改的器件位号后重试，当前未生成修改计划，也未修改工程。"
            )

    # 只读查询权限判定（与修改授权显式解耦）：
    # - 纯只读任务：仅允许查询明确提到的对象（若未指定对象则允许只读查询）；
    # - 明确编辑任务中：
    #   * 若模型试图替代缺失目标、查询受保护/正文引用/非目标器件 -> 查询入口即刻拦截；
    #   * 若模型诚实查询缺失目标本身（如 find_component("C901")）或重复位号本身 -> 允许进入 find_component 返回原生 DESIGNATOR_NOT_FOUND / AMBIGUOUS_DESIGNATOR；
    #   * 若目标未明确指定或存在多候选 -> 允许必要只读查询以辅助澄清，但绝不授予修改权限（allowed_for_edit=False）。
    if readonly_query_only:
        allowed_query_set = query_refs or all_instr
        if req_ref and allowed_query_set and not any(r.casefold() == req_cf for r in allowed_query_set):
            allowed_for_query = False
            query_reason = "readonly_unmentioned_designator"
            query_msg = (
                f"用户只读查询指向器件 {', '.join(allowed_query_set)}，但模型请求查找了未指定的器件 {req_ref}，已阻止错误查询。"
            )
        else:
            allowed_for_query = True
            query_reason = None
            query_msg = None
    elif req_ref is None:
        allowed_for_query = True
        query_reason = None
        query_msg = None
    else:
        if in_query or (conflicting and any(r.casefold() == req_cf for r in conflicting)):
            allowed_for_query = True
            query_reason = None
            query_msg = None
        elif auth_status == AUTH_STATUS_AUTHORIZED:
            allowed_for_query = True
            query_reason = None
            query_msg = None
        elif auth_status == AUTH_STATUS_TARGET_MISSING and in_editable:
            # 模型按用户真实指定的缺失位号查询，交由 find_component 返回原生 DESIGNATOR_NOT_FOUND
            allowed_for_query = True
            query_reason = None
            query_msg = None
        elif auth_status == AUTH_STATUS_AMBIGUOUS_PROJECT_IDENTITY and in_editable:
            # 交由 find_component 返回原生 AMBIGUOUS_DESIGNATOR
            allowed_for_query = True
            query_reason = None
            query_msg = None
        elif auth_status == AUTH_STATUS_MULTIPLE_TARGETS and in_editable:
            # 多候选/多目标时允许只读查询其中一个候选，但在提议期严格拦截修改计划
            allowed_for_query = True
            query_reason = None
            query_msg = None
        elif auth_status == AUTH_STATUS_TARGET_UNSPECIFIED and not in_protected and not in_quoted_only:
            # 目标未明确指定时允许必要只读查询，但绝不授予修改权限（allowed_for_edit=False）
            allowed_for_query = True
            query_reason = None
            query_msg = None
        else:
            allowed_for_query = False
            query_reason = edit_reason
            query_msg = edit_msg

    target_identity_verified = bool(
        allowed_for_edit and req_ref is not None and not identity_mismatch_detail
    )
    audit_record = {
        "check_scope": "target_identity_only",
        "auth_status": auth_status,
        "authorized": allowed_for_edit,
        "target_identity_verified": target_identity_verified,
        "authorized_target": authorized_target,
        "user_specified_targets": editable,
        "expected_designators": editable,
        "project_matched_targets": existing_editable,
        "missing_target_designators": missing_targets,
        "protected_designators": protected,
        "quoted_only_designators": quoted_only,
        "requested_designator": req_ref,
        "queried_designator": queried_designator or req_ref,
        "proposed_designator": proposed_designator,
        "suggested_project_designators": suggestions,
        "query_allowed": allowed_for_query,
        "edit_allowed": allowed_for_edit,
        "reason": edit_reason if not allowed_for_edit else "authorized_unique_target",
    }

    return {
        "auth_status": auth_status,
        "authorized": allowed_for_edit,
        "authorized_target": authorized_target,
        "allowed_for_query": allowed_for_query,
        "allowed_for_edit": allowed_for_edit,
        "recommended_status": recommended_status,
        "recommended_stop_reason": recommended_stop_reason,
        "reason": edit_reason if not allowed_for_edit else query_reason,
        "query_reason": query_reason,
        "message": query_msg if not allowed_for_query else edit_msg,
        "edit_message": edit_msg,
        "editable_designators": editable,
        "existing_editable_designators": existing_editable,
        "missing_target_designators": missing_targets,
        "protected_designators": protected,
        "quoted_only_designators": quoted_only,
        "suggested_project_designators": suggestions,
        "audit_record": audit_record,
        "scope": scope,
    }
