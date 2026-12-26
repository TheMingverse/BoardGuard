"""采集边界的严格类型及重复键检查。"""
from hashlib import sha256
import json

from boardguard.core.errors import BoardGuardError


def require(condition, code, where=""):
    if not condition:
        raise BoardGuardError(code, f"工程读取已停止，校验未通过（{code}）",
                              details={"location": where}, exit_code=2)


def text(value):
    return type(value) is str and bool(value) and value.strip() == value and value.isprintable()


def decode(data):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "DUPLICATE_JSON_KEY")
        return obj

    def invalid(value):
        raise ValueError(value)

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("ascii")).hexdigest()


def indexed(rows, key="id"):
    require(type(rows) is list, "INCOMPLETE_LIST", key)
    result = {}
    for row in rows:
        require(type(row) is dict and text(row.get(key)), "MISSING_ID", key)
        require(row[key] not in result, "DUPLICATE_ID", key)
        result[row[key]] = row
    return result
