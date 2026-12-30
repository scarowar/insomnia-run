from collections.abc import Callable, Mapping
from copy import copy as shallow_copy
from copy import deepcopy
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from enum import Enum
import json
import math
import re
from types import UnionType
from typing import (
    Any,
    ClassVar,
    Final,
    Literal,
    Optional,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from .cli_options import MAX_EXECUTION_TIMEOUT

_T = TypeVar("_T", bound="DataModel")
_MISSING = object()
_ASCII_INT_RE = re.compile(r"\A[+-]?\d+\Z", re.ASCII)

_TYPE_STR = "string"
_TYPE_INT = "integer"
_TYPE_OBJ = "object"
_TYPE_NULL = "null"
_TYPE_MAP = {
    int: _TYPE_INT,
    str: _TYPE_STR,
    bool: "boolean",
    float: "number",
    type(None): _TYPE_NULL,
}
_NONNEG_FIELDS = frozenset({"duration_seconds", "iteration"})
_KEY_TYPE = "type"
_KEY_TITLE = "title"
_KEY_DEFAULT = "default"
_KEY_REF = "$ref"
_MSG_STR = "Input should be a valid string"
_MSG_INT = "Input should be a valid integer"
_MSG_NONNEG_NUM = "Input should be a finite number greater than or equal to 0"
_MSG_NESTING_LIMIT = "Payload nesting exceeds limit"
_ERR_STR = "string_type"
_ERR_GTE = "greater_than_equal"
_ERR_RECURSION = "recursion_error"
_KIND_PROTOCOL: Final = "protocol"
_RUN_ERROR_KINDS = frozenset({"execution", "timeout", _KIND_PROTOCOL})
_SOURCE_NATIVE: Final = "native"
_REPORT_SOURCES = frozenset({_SOURCE_NATIVE, "tap"})
_REPORT_DEFS_ORDER = (
    "InsoResult",
    "InsoStatus",
    "RequestExecution",
    "RunError",
    "RunType",
)

_FieldValidator = Callable[[Any, tuple[str | int, ...], list[dict[str, Any]]], Any]
_FieldPlan = tuple[str, Any, Any, _FieldValidator | None, tuple[str]]
_ExtraValidator = tuple[str, _FieldValidator, tuple[str]]
_FIELD_CACHE: dict[type, tuple[Any, ...]] = {}
_PLAN_CACHE: dict[
    type,
    tuple[
        Mapping[str, _FieldValidator],
        dict[str, _FieldValidator],
        tuple[_FieldPlan, ...],
        tuple[_ExtraValidator, ...],
    ],
] = {}


def _dataclass_fields(cls: type) -> tuple[Any, ...]:
    cached = _FIELD_CACHE.get(cls)
    if cached is None:
        cached = fields(cls)
        _FIELD_CACHE[cls] = cached
    return cached


def _class_plan(
    cls: type[Any],
) -> tuple[tuple[_FieldPlan, ...], tuple[_ExtraValidator, ...]]:
    validators = cls._validators
    cached = _PLAN_CACHE.get(cls)
    if cached is not None and cached[0] is validators and cached[1] == validators:
        return cached[2], cached[3]
    flds = _dataclass_fields(cls)
    field_names = {item.name for item in flds}
    plan = tuple(
        (
            item.name,
            item.default,
            item.default_factory,
            validators.get(item.name),
            (item.name,),
        )
        for item in flds
    )
    extra = tuple(
        (name, validator, (name,))
        for name, validator in validators.items()
        if name not in field_names
    )
    _PLAN_CACHE[cls] = (validators, dict(validators), plan, extra)
    return plan, extra


class ValidationError(ValueError):
    """Schema or option validation failure without echoing raw input values."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self._errors = [dict(item) for item in errors]
        locs = ", ".join(
            ".".join(str(part) for part in item.get("loc", ())) or "<root>"
            for item in self._errors
        )
        super().__init__(
            f"{len(self._errors)} validation error(s) for field(s): {locs}"
        )

    def errors(self, *, include_input: bool = True) -> list[dict[str, Any]]:
        _ = include_input
        return [dict(item) for item in self._errors]


def _make_error(
    loc: tuple[str | int, ...], msg: str, err_type: str = "value_error"
) -> dict[str, Any]:
    return {"loc": loc, "msg": msg, "type": err_type}


def _json_default(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _dump_value(value: Any) -> Any:
    if isinstance(value, DataModel):
        return value.model_dump()
    if isinstance(value, list):
        return [_dump_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_dump_value(item) for item in value)
    if isinstance(value, dict):
        return {key: _dump_value(item) for key, item in value.items()}
    return value


def _opt(validator: _FieldValidator) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> Any:
        return None if value is None else validator(value, loc, errors)

    return _validate


def _to_strict_int(value: Any) -> Optional[int]:
    if type(value) is int:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _strict_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> int:
    if type(value) is int:
        return value
    parsed = _to_strict_int(value)
    if parsed is not None:
        return parsed
    errors.append(_make_error(loc, _MSG_INT, "int_type"))
    return 0


def _nonneg_strict_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[int]:
    parsed = value if type(value) is int else _to_strict_int(value)
    if parsed is None:
        errors.append(_make_error(loc, _MSG_INT, "int_type"))
        return None
    if parsed < 0:
        errors.append(
            _make_error(loc, "Input should be greater than or equal to 0", _ERR_GTE)
        )
        return None
    return parsed


def _parse_option_int_value(
    value: Any,
    loc: tuple[str | int, ...],
    errors: list[dict[str, Any]],
) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _ASCII_INT_RE.fullmatch(value) is not None:
        try:
            return int(value)
        except ValueError:
            errors.append(
                _make_error(
                    loc,
                    "Unable to parse input string as an integer, exceeded maximum size",
                    "int_parsing_size",
                )
            )
            return None
    errors.append(_make_error(loc, _MSG_INT, "int_parsing"))
    return None


def _coerce_option_int(
    value: Any,
    loc: tuple[str | int, ...],
    errors: list[dict[str, Any]],
    *,
    minimum: int,
    maximum: int | None = None,
) -> Optional[int]:
    parsed = _parse_option_int_value(value, loc, errors)
    if parsed is None:
        return None
    if parsed < minimum:
        err_type = "greater_than" if minimum == 1 else _ERR_GTE
        msg = (
            "Input should be greater than 0"
            if minimum == 1
            else "Input should be greater than or equal to 0"
        )
        errors.append(_make_error(loc, msg, err_type))
        return None
    if maximum is not None and parsed > maximum:
        errors.append(
            _make_error(
                loc,
                f"Input should be less than or equal to {maximum}",
                "less_than_equal",
            )
        )
        return None
    return parsed


def _make_option_int(minimum: int) -> _FieldValidator:
    return _opt(
        lambda val, loc, errs: _coerce_option_int(val, loc, errs, minimum=minimum)
    )


def _req_positive_option_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> int:
    result = _coerce_option_int(
        value, loc, errors, minimum=1, maximum=MAX_EXECUTION_TIMEOUT
    )
    return 1 if result is None else result


def _strict_str(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> str:
    if type(value) is str:
        return value
    if isinstance(value, str):
        return value
    errors.append(_make_error(loc, _MSG_STR, _ERR_STR))
    return ""


def _strict_bool(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> bool:
    if type(value) is bool:
        return value
    errors.append(_make_error(loc, "Input should be a valid boolean", "bool_type"))
    return False


def _nonneg_float(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[float]:
    if type(value) is float and math.isfinite(value) and value >= 0.0:
        return value + 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(_make_error(loc, _MSG_NONNEG_NUM, "float_type"))
        return None
    try:
        number = float(value)
    except OverflowError:
        errors.append(_make_error(loc, _MSG_NONNEG_NUM, _ERR_GTE))
        return None
    if not math.isfinite(number) or number < 0:
        errors.append(_make_error(loc, _MSG_NONNEG_NUM, _ERR_GTE))
        return None
    return number + 0.0


def _try_enum_value(enum_cls: type[Enum], by_value: dict[Any, Enum], value: Any) -> Any:
    if type(value) is enum_cls or isinstance(value, enum_cls):
        return value
    if type(value) is str:
        found = by_value.get(value)
        if found is not None:
            return found
    if isinstance(value, str):
        try:
            return enum_cls(value)
        except ValueError:
            return _MISSING
    return _MISSING


def _make_enum(enum_cls: type[Enum]) -> _FieldValidator:
    by_value = {member.value: member for member in enum_cls.__members__.values()}

    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> Any:
        resolved = _try_enum_value(enum_cls, by_value, value)
        if resolved is not _MISSING:
            return resolved
        errors.append(
            _make_error(loc, f"Input should be a valid {enum_cls.__name__}", "enum")
        )
        return value

    return _validate


def _make_literal_str(allowed: frozenset[str]) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> str:
        if isinstance(value, str) and value in allowed:
            return value
        errors.append(
            _make_error(loc, "Input should match an allowed literal", "literal_error")
        )
        return ""

    return _validate


def _schema_version(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> int:
    if _to_strict_int(value) == 1:
        return 1
    errors.append(_make_error(loc, "Input should be 1", "literal_error"))
    return 0


def _str_list(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> list[str]:
    if not isinstance(value, list):
        errors.append(_make_error(loc, "Input should be a valid list", "list_type"))
        return []
    result: list[str] = []
    append = result.append
    for index, item in enumerate(value):
        if isinstance(item, str):
            append(item)
        else:
            errors.append(_make_error((*loc, index), _MSG_STR, _ERR_STR))
    return result


def _str_dict(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> dict[str, str]:
    if type(value) is dict:
        if not value or all(
            type(k) is str and type(v) is str for k, v in value.items()
        ):
            return dict(value)
    elif not isinstance(value, dict):
        errors.append(
            _make_error(loc, "Input should be a valid dictionary", "dict_type")
        )
        return {}
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            errors.append(_make_error((*loc, "<key>"), _MSG_STR, _ERR_STR))
        else:
            result[key] = item
    return result


def _env_var(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[list[str] | dict[str, str]]:
    if value is None:
        return None
    if isinstance(value, list):
        return _str_list(value, loc, errors)
    if isinstance(value, dict):
        return _str_dict(value, loc, errors)
    errors.append(
        _make_error(loc, "Input should be a valid list or dictionary", "union_error")
    )
    return None


def _append_nested_errors(
    exc: ValidationError,
    loc: tuple[str | int, ...],
    errors: list[dict[str, Any]],
) -> None:
    errors.extend(
        _make_error((*loc, *issue["loc"]), issue["msg"], issue["type"])
        for issue in exc.errors(include_input=False)
    )


def _make_model_list(model_cls: type[Any]) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> list[Any]:
        if not isinstance(value, list):
            errors.append(_make_error(loc, "Input should be a valid list", "list_type"))
            return []
        validate = model_cls.model_validate
        result: list[Any] = []
        append = result.append
        for index, item in enumerate(value):
            try:
                append(validate(item))
            except ValidationError as exc:
                _append_nested_errors(exc, (*loc, index), errors)
        return result

    return _validate


def _make_opt_model(model_cls: type[Any]) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> Any:
        if value is None:
            return None
        try:
            return model_cls.model_validate(value)
        except ValidationError as exc:
            _append_nested_errors(exc, loc, errors)
            return None

    return _validate


_OPT_STR = _opt(_strict_str)
_OPT_INT = _opt(_strict_int)
_OPT_NONNEG_INT = _opt(_nonneg_strict_int)
_OPT_NONNEG_FLOAT = _opt(_nonneg_float)
_OPT_STR_LIST = _opt(_str_list)


@dataclass(frozen=True)
class _FieldInfo:
    annotation: Any


class _ModelFieldsDescriptor:
    def __get__(self, instance: Any, owner: type[Any]) -> Any:
        _ = instance
        if not is_dataclass(owner):
            return self
        return {
            item.name: _FieldInfo(annotation=item.type)
            for item in _dataclass_fields(owner)
        }


def _resolve_missing(
    default: Any,
    factory: Any,
    loc: tuple[str],
    errors: list[dict[str, Any]],
) -> Any:
    if factory is not MISSING:
        return factory()
    if default is not MISSING:
        return default
    errors.append(_make_error(loc, "Field required", "missing"))
    return _MISSING


def _title(name: str) -> str:
    return name.replace("_", " ").title()


def _literal_schema(args: tuple[Any, ...]) -> dict[str, Any]:
    if len(args) == 1:
        return {"const": args[0], _KEY_TYPE: _TYPE_MAP[type(args[0])]}
    arg_types = {_TYPE_MAP.get(type(arg)) for arg in args}
    spec: dict[str, Any] = {"enum": list(args)}
    if len(arg_types) == 1 and None not in arg_types:
        spec[_KEY_TYPE] = next(iter(arg_types))
    return spec


def _def_schema(tp: type[Any], defs: dict[str, Any]) -> dict[str, Any]:
    name = tp.__name__
    if issubclass(tp, Enum):
        if name not in defs:
            defs[name] = {
                "enum": [m.value for m in tp],
                _KEY_TITLE: name,
                _KEY_TYPE: _TYPE_STR,
            }
        return {_KEY_REF: f"#/$defs/{name}"}
    if name not in defs:
        defs[name] = {}
        defs[name] = _object_schema(tp, defs)
    return {_KEY_REF: f"#/$defs/{name}"}


def _union_schema(
    args: tuple[Any, ...], defs: dict[str, Any], field_name: str
) -> dict[str, Any]:
    branches = [
        _schema_for_type(arg, defs, field_name) for arg in args if arg is not type(None)
    ]
    if type(None) in args:
        branches.append({_KEY_TYPE: _TYPE_NULL})
    return {"anyOf": branches}


def _schema_for_type(tp: Any, defs: dict[str, Any], field_name: str) -> dict[str, Any]:
    if tp in _TYPE_MAP:
        spec: dict[str, Any] = {_KEY_TYPE: _TYPE_MAP[tp]}
        if field_name in _NONNEG_FIELDS and tp in (int, float):
            spec["minimum"] = 0
        return spec
    origin = get_origin(tp)
    if origin is Literal:
        return _literal_schema(get_args(tp))
    if origin in (Union, UnionType):
        return _union_schema(get_args(tp), defs, field_name)
    if origin is list:
        return {
            "items": _schema_for_type(get_args(tp)[0], defs, ""),
            _KEY_TYPE: "array",
        }
    if origin is dict:
        return {
            "additionalProperties": _schema_for_type(get_args(tp)[1], defs, ""),
            _KEY_TYPE: _TYPE_OBJ,
        }
    if isinstance(tp, type) and issubclass(tp, (Enum, DataModel)):
        return _def_schema(tp, defs)
    raise TypeError(f"Unsupported schema annotation: {tp!r}")


def _is_ref_schema(spec: dict[str, Any]) -> bool:
    if _KEY_REF in spec:
        return True
    branches = spec.get("anyOf")
    return (
        isinstance(branches, list)
        and len(branches) == 2
        and branches[1] == {_KEY_TYPE: _TYPE_NULL}
        and _KEY_REF in branches[0]
    )


def _schema_for_field(
    item: Any, field_type: Any, defs: dict[str, Any]
) -> dict[str, Any]:
    spec = _schema_for_type(field_type, defs, item.name)
    if not _is_ref_schema(spec):
        spec[_KEY_TITLE] = _title(item.name)
    if item.default is not MISSING:
        spec[_KEY_DEFAULT] = (
            item.default.value if isinstance(item.default, Enum) else item.default
        )
    return spec


def _object_schema(cls: type[Any], defs: dict[str, Any]) -> dict[str, Any]:
    flds = _dataclass_fields(cls)
    hints = get_type_hints(cls, localns={cls.__name__: cls})
    return {
        "properties": {
            item.name: _schema_for_field(item, hints.get(item.name, item.type), defs)
            for item in flds
        },
        "required": [
            item.name
            for item in flds
            if item.default is MISSING and item.default_factory is MISSING
        ],
        _KEY_TITLE: cls.__name__,
        _KEY_TYPE: _TYPE_OBJ,
    }


@dataclass(kw_only=True)
class DataModel:
    __slots__ = ()
    model_fields: ClassVar[_ModelFieldsDescriptor] = _ModelFieldsDescriptor()
    _validators: ClassVar[Mapping[str, _FieldValidator]] = {}

    def __post_init__(self) -> None:
        if not self._validators:
            return
        errors: list[dict[str, Any]] = []
        updates: list[tuple[str, Any]] = []
        plan, extra = _class_plan(type(self))
        for name, _, _, validator, loc in plan:
            if validator is None:
                continue
            raw = getattr(self, name)
            validated = validator(raw, loc, errors)
            if validated is not raw:
                updates.append((name, validated))
        for name, validator, loc in extra:
            raw = getattr(self, name)
            validated = validator(raw, loc, errors)
            if validated is not raw:
                updates.append((name, validated))
        if errors:
            raise ValidationError(errors)
        setattr_ = object.__setattr__
        for name, val in updates:
            setattr_(self, name, val)

    def model_dump(self, *, exclude: set[str] | None = None) -> dict[str, Any]:
        excluded = exclude or set()
        return {
            item.name: _dump_value(getattr(self, item.name))
            for item in _dataclass_fields(type(self))
            if item.name not in excluded
        }

    def model_dump_json(
        self,
        *,
        indent: int | None = None,
        exclude: set[str] | None = None,
    ) -> str:
        payload = self.model_dump(exclude=exclude)
        if indent is None:
            return json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                default=_json_default,
            )
        return json.dumps(
            payload,
            indent=indent,
            ensure_ascii=False,
            allow_nan=False,
            default=_json_default,
        )

    def model_copy(
        self: _T,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> _T:
        if update:
            allowed = {item.name for item in _dataclass_fields(type(self))}
            unknown = [key for key in update if key not in allowed]
            if unknown:
                raise ValueError(
                    f"Unknown field(s) in model_copy update: {', '.join(map(str, unknown))}"
                )
        cloned = deepcopy(self) if deep else shallow_copy(self)
        if update:
            for key, val in update.items():
                object.__setattr__(cloned, key, val)
        return cloned

    @staticmethod
    def _apply_revalidated(
        instance: Any, name: str, raw: Any, val: Any, *, in_place: bool
    ) -> None:
        if val is raw:
            return
        if in_place and type(raw) is dict and type(val) is dict:
            raw.clear()
            raw.update(val)
        elif in_place and type(raw) is list and type(val) is list:
            raw[:] = val
        else:
            object.__setattr__(instance, name, val)

    @classmethod
    def _revalidate_instance(cls: type[_T], data: _T) -> _T:
        errors: list[dict[str, Any]] = []
        pending: list[tuple[str, Any, Any]] = []
        raw_counts: dict[int, int] = {}
        plan, _ = _class_plan(type(data))
        try:
            instance = deepcopy(data)
            for name, default, factory, validator, loc in plan:
                raw = getattr(instance, name, _MISSING)
                if raw is _MISSING:
                    val = _resolve_missing(default, factory, loc, errors)
                    if val is _MISSING:
                        continue
                    object.__setattr__(instance, name, val)
                elif validator is not None:
                    val = validator(raw, loc, errors)
                    pending.append((name, raw, val))
                    raw_id = id(raw)
                    raw_counts[raw_id] = raw_counts.get(raw_id, 0) + 1
        except RecursionError as exc:
            raise ValidationError(
                [_make_error((), _MSG_NESTING_LIMIT, _ERR_RECURSION)]
            ) from exc
        if errors:
            raise ValidationError(errors)
        for name, raw, val in pending:
            cls._apply_revalidated(
                instance, name, raw, val, in_place=raw_counts[id(raw)] == 1
            )
        return instance

    @classmethod
    def model_validate(cls: type[_T], data: Any) -> _T:
        if isinstance(data, cls):
            return cls._revalidate_instance(data)
        if type(data) is not dict and not isinstance(data, Mapping):
            raise ValidationError(
                [_make_error((), "Input should be a valid dictionary", "model_type")]
            )
        errors: list[dict[str, Any]] = []
        instance = object.__new__(cls)
        setattr_ = object.__setattr__
        get_ = data.get
        plan, _ = _class_plan(cls)
        try:
            for name, default, factory, validator, loc in plan:
                raw = get_(name, _MISSING)
                if raw is _MISSING:
                    val = _resolve_missing(default, factory, loc, errors)
                    if val is _MISSING:
                        continue
                elif validator is not None:
                    val = validator(raw, loc, errors)
                else:
                    val = raw
                setattr_(instance, name, val)
        except RecursionError as exc:
            raise ValidationError(
                [_make_error((), _MSG_NESTING_LIMIT, _ERR_RECURSION)]
            ) from exc
        if errors:
            raise ValidationError(errors)
        return instance

    @classmethod
    def model_validate_json(cls: type[_T], payload: str | bytes | bytearray) -> _T:
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError, RecursionError):
            parsed = _MISSING
        if parsed is _MISSING:
            raise ValidationError(
                [_make_error((), "Invalid JSON payload", "json_invalid")]
            )
        try:
            return cls.model_validate(parsed)
        except RecursionError as exc:
            raise ValidationError(
                [_make_error((), _MSG_NESTING_LIMIT, _ERR_RECURSION)]
            ) from exc


class RunType(str, Enum):
    COLLECTION = "collection"
    TEST = "test"


class InsoStatus(str, Enum):
    # TAP status value, not a credential.
    PASS = "PASS"  # nosec B105
    FAIL = "FAIL"
    SKIP = "SKIP"


@dataclass(kw_only=True, slots=True)
class InsoResult(DataModel):
    id: int
    status: InsoStatus
    description: str
    message: Optional[str] = None
    duration_seconds: Optional[float] = None
    execution_id: Optional[int] = None

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        "id": _strict_int,
        "status": _make_enum(InsoStatus),
        "description": _strict_str,
        "message": _OPT_STR,
        "duration_seconds": _OPT_NONNEG_FLOAT,
        "execution_id": _OPT_INT,
    }


@dataclass(kw_only=True, slots=True)
class RequestExecution(DataModel):
    id: int
    request_id: Optional[str] = None
    name: str
    iteration: Optional[int] = None
    status_code: Optional[int] = None
    status: Optional[str] = None
    duration_seconds: Optional[float] = None
    headers: dict[str, str] = field(default_factory=dict)

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        "id": _strict_int,
        "request_id": _OPT_STR,
        "name": _strict_str,
        "iteration": _OPT_NONNEG_INT,
        "status_code": _OPT_INT,
        "status": _OPT_STR,
        "duration_seconds": _OPT_NONNEG_FLOAT,
        "headers": _str_dict,
    }


@dataclass(kw_only=True, slots=True)
class RunError(DataModel):
    kind: Literal["execution", "timeout", "protocol"]
    message: str

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        "kind": _make_literal_str(_RUN_ERROR_KINDS),
        "message": _strict_str,
    }


@dataclass(kw_only=True, slots=True)
class InsoRunReport(DataModel):
    schema_version: Literal[1] = 1
    run_type: RunType = RunType.COLLECTION
    target_name: Optional[str] = None
    raw_output: Optional[str] = None
    duration_seconds: Optional[float] = None
    tap_version: int = 13
    plan_start: int = 1
    plan_end: int
    results: list[InsoResult] = field(default_factory=list)
    executions: list[RequestExecution] = field(default_factory=list)
    source: Literal["native", "tap"] = "tap"
    complete: bool = True
    run_error: Optional[RunError] = None

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        "schema_version": _schema_version,
        "run_type": _make_enum(RunType),
        "target_name": _OPT_STR,
        "raw_output": _OPT_STR,
        "duration_seconds": _OPT_NONNEG_FLOAT,
        "tap_version": _strict_int,
        "plan_start": _strict_int,
        "plan_end": _strict_int,
        "results": _make_model_list(InsoResult),
        "executions": _make_model_list(RequestExecution),
        "source": _make_literal_str(_REPORT_SOURCES),
        "complete": _strict_bool,
        "run_error": _make_opt_model(RunError),
    }

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        defs: dict[str, Any] = {}
        root = _object_schema(cls, defs)
        ordered = {k: defs[k] for k in _REPORT_DEFS_ORDER if k in defs}
        for key, value in defs.items():
            ordered.setdefault(key, value)
        return {"$defs": ordered, **root}

    @property
    def request_count(self) -> Optional[int]:
        return len(self.executions) if self.source == _SOURCE_NATIVE else None

    @property
    def exit_code(self) -> int:
        if self.run_error or (not self.complete and not self.failed_count):
            return 3
        return 1 if self.failed_count else 0

    @property
    def evidence_error(self) -> Optional[RunError]:
        if self.run_error:
            return self.run_error
        if not self.complete and not self.failed_count:
            return RunError(kind=_KIND_PROTOCOL, message="Run evidence is incomplete.")
        return None

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.status == InsoStatus.PASS)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if r.status == InsoStatus.FAIL)

    @property
    def skipped_count(self) -> int:
        return sum(1 for r in self.results if r.status == InsoStatus.SKIP)

    @property
    def total_tests(self) -> int:
        return len(self.results)

    @property
    def success_rate(self) -> float:
        if self.total_tests == 0:
            return 0.0
        return (self.passed_count / self.total_tests) * 100.0


_COMMON_OPTION_VALIDATORS: dict[str, _FieldValidator] = {
    "working_dir": _strict_str,
    "identifier": _OPT_STR,
    "environment": _OPT_STR,
    "request_timeout": _make_option_int(0),
    "bail": _strict_bool,
    "disable_cert_validation": _strict_bool,
    "https_proxy": _OPT_STR,
    "http_proxy": _OPT_STR,
    "no_proxy": _OPT_STR,
    "data_folders": _OPT_STR_LIST,
    "verbose": _strict_bool,
    "execution_timeout": _req_positive_option_int,
}


@dataclass(kw_only=True)
class _InsoOptions(DataModel):
    working_dir: str
    identifier: Optional[str] = None
    environment: Optional[str] = None
    request_timeout: Optional[int] = None
    bail: bool = False
    disable_cert_validation: bool = False
    https_proxy: Optional[str] = None
    http_proxy: Optional[str] = None
    no_proxy: Optional[str] = None
    data_folders: Optional[list[str]] = None
    verbose: bool = False
    execution_timeout: int = 300


@dataclass(kw_only=True)
class InsoCollectionOptions(_InsoOptions):
    request_name_pattern: Optional[str] = None
    item: Optional[list[str]] = None
    globals: Optional[str] = None
    delay_request: Optional[int] = None
    env_var: Optional[list[str] | dict[str, str]] = None
    iteration_count: Optional[int] = None
    iteration_data: Optional[str] = None
    capture_response_headers: list[str] = field(default_factory=list)

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        **_COMMON_OPTION_VALIDATORS,
        "request_name_pattern": _OPT_STR,
        "item": _OPT_STR_LIST,
        "globals": _OPT_STR,
        "delay_request": _make_option_int(0),
        "env_var": _env_var,
        "iteration_count": _make_option_int(1),
        "iteration_data": _OPT_STR,
        "capture_response_headers": _str_list,
    }


@dataclass(kw_only=True)
class InsoTestOptions(_InsoOptions):
    test_name_pattern: Optional[str] = None
    keep_file: bool = False

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        **_COMMON_OPTION_VALIDATORS,
        "test_name_pattern": _OPT_STR,
        "keep_file": _strict_bool,
    }
