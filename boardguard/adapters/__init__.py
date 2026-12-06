"""外部工具适配器（嘉立创EDA CLI 与独立验收器）。"""

from boardguard.adapters.easyeda import (
    VERIFIER_SCRIPT,
    WRITE_SCRIPT,
    execute_whitelisted_edit,
    native_modify_attribute,
    query_doctor,
    read_schematic_probe,
    resolve_cli,
    run_independent_verifier,
)

__all__ = [
    "VERIFIER_SCRIPT",
    "WRITE_SCRIPT",
    "execute_whitelisted_edit",
    "native_modify_attribute",
    "query_doctor",
    "read_schematic_probe",
    "resolve_cli",
    "run_independent_verifier",
]
