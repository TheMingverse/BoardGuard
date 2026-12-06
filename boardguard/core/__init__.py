"""BoardGuard 核心工程查询、契约与白名单定义。"""

from boardguard.core.contract import (
    FIELD_TO_OPERATION,
    OPERATION_WHITELIST,
    WHITELIST_FIELDS,
    build_plan,
    derive_contract_from_plan,
    freeze_contract,
    verify_frozen_contract,
)
from boardguard.core.errors import BoardGuardError
from boardguard.core.project import (
    compute_manifest,
    find_component,
    get_component_attribute,
    inspect_project,
)

__all__ = [
    "BoardGuardError",
    "FIELD_TO_OPERATION",
    "OPERATION_WHITELIST",
    "WHITELIST_FIELDS",
    "build_plan",
    "compute_manifest",
    "derive_contract_from_plan",
    "find_component",
    "freeze_contract",
    "get_component_attribute",
    "inspect_project",
    "verify_frozen_contract",
]
