from collections.abc import Callable, Mapping
from copy import copy as shallow_copy
from copy import deepcopy
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from enum import Enum
import json
import math
import re
from typing import Any, ClassVar, Literal, Optional, TypeVar

_T = TypeVar("_T", bound="DataModel")
_MISSING = object()
_ASCII_INT_RE = re.compile(r"\A[+-]?\d+\Z", re.ASCII)
_TYPE_STRING = "string"
_TYPE_INTEGER = "integer"
_TYPE_NUMBER = "number"
_TYPE_BOOLEAN = "boolean"
_TYPE_OBJECT = "object"
_TYPE_ARRAY = "array"
_TYPE_NULL = "null"
_KEY_TYPE = "type"
_KEY_TITLE = "title"
_KEY_DEFAULT = "default"
_KEY_ANY_OF = "anyOf"
_KEY_REF = "$ref"
_KEY_ENUM = "enum"
_KEY_MINIMUM = "minimum"
_KEY_PROPERTIES = "properties"
_KEY_REQUIRED = "required"
_MSG_MUST_BE_INT = "Input should be a valid integer"
_MSG_MUST_BE_STR = "Input should be a valid string"
_MSG_MUST_BE_BOOL = "Input should be a valid boolean"
_MSG_MUST_BE_NONNEG_NUM = "Input should be a finite number greater than or equal to 0"
_MSG_FIELD_REQUIRED = "Field required"
_ERR_STRING_TYPE = "string_type"
_ERR_GREATER_THAN_EQUAL = "greater_than_equal"
_TITLE_DURATION_SECONDS = "Duration Seconds"
_TITLE_MESSAGE = "Message"
_KIND_EXECUTION: Literal["execution"] = "execution"
_KIND_TIMEOUT: Literal["timeout"] = "timeout"
_KIND_PROTOCOL: Literal["protocol"] = "protocol"
_SOURCE_NATIVE: Literal["native"] = "native"
_FIELD_DESCRIPTION = "description"
_FIELD_STATUS = "status"
_FIELD_DURATION_SECONDS = "duration_seconds"
_FIELD_EXECUTION_ID = "execution_id"
_FIELD_REQUEST_ID = "request_id"
_FIELD_ITERATION = "iteration"
_FIELD_STATUS_CODE = "status_code"
_FIELD_HEADERS = "headers"
_FIELD_MESSAGE = "message"
_FIELD_PLAN_END = "plan_end"
_DEF_INSO_RESULT = "InsoResult"
_DEF_INSO_STATUS = "InsoStatus"
_DEF_REQUEST_EXECUTION = "RequestExecution"
_DEF_RUN_ERROR = "RunError"
_DEF_RUN_TYPE = "RunType"

_RUN_ERROR_KINDS = frozenset({_KIND_EXECUTION, _KIND_TIMEOUT, _KIND_PROTOCOL})
_REPORT_SOURCES = frozenset({_SOURCE_NATIVE, "tap"})

_FieldValidator = Callable[[Any, tuple[str | int, ...], list[dict[str, Any]]], Any]
_FIELD_CACHE: dict[type, tuple[Any, ...]] = {}


def _dataclass_fields(cls: type) -> tuple[Any, ...]:
    cached = _FIELD_CACHE.get(cls)
    if cached is None:
        cached = fields(cls)
        _FIELD_CACHE[cls] = cached
    return cached


def _is_opt_str(value: Any) -> bool:
    return value is None or type(value) is str


def _is_opt_int(value: Any) -> bool:
    return value is None or type(value) is int


def _is_opt_nonneg_int(value: Any) -> bool:
    return value is None or (type(value) is int and value >= 0)


def _is_opt_nonneg_float(value: Any) -> bool:
    return value is None or (
        type(value) is float and math.isfinite(value) and value >= 0.0
    )


def _is_str_dict(value: Any) -> bool:
    if type(value) is not dict:
        return False
    if not value:
        return True
    return all(type(k) is str and type(v) is str for k, v in value.items())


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


def _to_strict_int(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _strict_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> int:
    parsed = _to_strict_int(value)
    if parsed is not None:
        return parsed
    errors.append(_make_error(loc, _MSG_MUST_BE_INT, "int_type"))
    return 0


def _optional_strict_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[int]:
    if value is None:
        return None
    return _strict_int(value, loc, errors)


def _optional_nonneg_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[int]:
    if value is None:
        return None
    parsed = _to_strict_int(value)
    if parsed is None:
        errors.append(_make_error(loc, _MSG_MUST_BE_INT, "int_type"))
        return None
    if parsed < 0:
        errors.append(
            _make_error(
                loc,
                "Input should be greater than or equal to 0",
                _ERR_GREATER_THAN_EQUAL,
            )
        )
        return None
    return parsed


def _coerce_option_int(
    value: Any,
    loc: tuple[str | int, ...],
    errors: list[dict[str, Any]],
    *,
    minimum: int,
) -> Optional[int]:
    parsed: int
    if isinstance(value, int) and not isinstance(value, bool):
        parsed = value
    elif isinstance(value, str) and _ASCII_INT_RE.fullmatch(value) is not None:
        try:
            parsed = int(value)
        except ValueError:
            errors.append(
                _make_error(
                    loc,
                    "Unable to parse input string as an integer, exceeded maximum size",
                    "int_parsing_size",
                )
            )
            return None
    else:
        errors.append(_make_error(loc, _MSG_MUST_BE_INT, "int_parsing"))
        return None
    if parsed < minimum:
        err_type = "greater_than" if minimum == 1 else _ERR_GREATER_THAN_EQUAL
        msg = (
            "Input should be greater than 0"
            if minimum == 1
            else "Input should be greater than or equal to 0"
        )
        errors.append(_make_error(loc, msg, err_type))
        return None
    return parsed


def _make_opt_int_validator(minimum: int) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> Optional[int]:
        if value is None:
            return None
        return _coerce_option_int(value, loc, errors, minimum=minimum)

    return _validate


def _req_positive_option_int(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> int:
    result = _coerce_option_int(value, loc, errors, minimum=1)
    return 1 if result is None else result


def _strict_str(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> str:
    if isinstance(value, str):
        return value
    errors.append(_make_error(loc, _MSG_MUST_BE_STR, _ERR_STRING_TYPE))
    return ""


def _optional_str(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[str]:
    if value is None:
        return None
    return _strict_str(value, loc, errors)


def _strict_bool(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> bool:
    if isinstance(value, bool):
        return value
    errors.append(_make_error(loc, _MSG_MUST_BE_BOOL, "bool_type"))
    return False


def _optional_nonneg_float(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(_make_error(loc, _MSG_MUST_BE_NONNEG_NUM, "float_type"))
        return None
    try:
        number = float(value)
    except OverflowError:
        errors.append(
            _make_error(loc, _MSG_MUST_BE_NONNEG_NUM, _ERR_GREATER_THAN_EQUAL)
        )
        return None
    if not math.isfinite(number) or number < 0:
        errors.append(
            _make_error(loc, _MSG_MUST_BE_NONNEG_NUM, _ERR_GREATER_THAN_EQUAL)
        )
        return None
    return number


def _make_enum_validator(enum_cls: type[Enum]) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> Any:
        if isinstance(value, enum_cls):
            return value
        if isinstance(value, str):
            try:
                return enum_cls(value)
            except ValueError:
                pass
        errors.append(
            _make_error(loc, f"Input should be a valid {enum_cls.__name__}", "enum")
        )
        return value

    return _validate


def _make_literal_str_validator(allowed: frozenset[str]) -> _FieldValidator:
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


def _schema_version_validator(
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
    for index, item in enumerate(value):
        if isinstance(item, str):
            result.append(item)
        else:
            errors.append(
                _make_error((*loc, index), _MSG_MUST_BE_STR, _ERR_STRING_TYPE)
            )
    return result


def _optional_str_list(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional[list[str]]:
    if value is None:
        return None
    return _str_list(value, loc, errors)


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


def _str_dict(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> dict[str, str]:
    if not isinstance(value, dict):
        errors.append(
            _make_error(loc, "Input should be a valid dictionary", "dict_type")
        )
        return {}
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            errors.append(
                _make_error((*loc, "<key>"), _MSG_MUST_BE_STR, _ERR_STRING_TYPE)
            )
        else:
            result[key] = item
    return result


def _env_var_validator(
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


def _make_model_list_validator(model_cls: type["DataModel"]) -> _FieldValidator:
    def _validate(
        value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
    ) -> list[Any]:
        if not isinstance(value, list):
            errors.append(_make_error(loc, "Input should be a valid list", "list_type"))
            return []
        result: list[Any] = []
        for index, item in enumerate(value):
            try:
                result.append(model_cls.model_validate(item))
            except ValidationError as exc:
                for issue in exc.errors(include_input=False):
                    errors.append(
                        _make_error(
                            (*loc, index, *issue["loc"]),
                            issue["msg"],
                            issue["type"],
                        )
                    )
        return result

    return _validate


def _optional_run_error(
    value: Any, loc: tuple[str | int, ...], errors: list[dict[str, Any]]
) -> Optional["RunError"]:
    if value is None:
        return None
    try:
        return RunError.model_validate(value)
    except ValidationError as exc:
        for issue in exc.errors(include_input=False):
            errors.append(
                _make_error((*loc, *issue["loc"]), issue["msg"], issue["type"])
            )
        return None


def _resolve_missing_field(item: Any, errors: list[dict[str, Any]]) -> Any:
    if item.default_factory is not MISSING:
        return item.default_factory()
    if item.default is not MISSING:
        return item.default
    errors.append(_make_error((item.name,), _MSG_FIELD_REQUIRED, "missing"))
    return _MISSING


def _construct_validated(cls: type[_T], values: Mapping[str, Any]) -> _T:
    instance = object.__new__(cls)
    for key, val in values.items():
        object.__setattr__(instance, key, val)
    return instance


@dataclass(kw_only=True)
class DataModel:
    __slots__ = ()
    model_fields: ClassVar[_ModelFieldsDescriptor] = _ModelFieldsDescriptor()
    _validators: ClassVar[Mapping[str, _FieldValidator]] = {}

    def __post_init__(self) -> None:
        if not self._validators:
            return
        errors: list[dict[str, Any]] = []
        updates: dict[str, Any] = {}
        for name, validator in self._validators.items():
            raw = getattr(self, name)
            updates[name] = validator(raw, (name,), errors)
        if errors:
            raise ValidationError(errors)
        for name, val in updates.items():
            object.__setattr__(self, name, val)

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
        cloned = deepcopy(self) if deep else shallow_copy(self)
        if update:
            for key, val in update.items():
                object.__setattr__(cloned, key, val)
        return cloned

    @classmethod
    def model_validate(cls: type[_T], data: Any) -> _T:
        if isinstance(data, cls):
            return data
        if type(data) is not dict and not isinstance(data, Mapping):
            raise ValidationError(
                [_make_error((), "Input should be a valid dictionary", "model_type")]
            )
        errors: list[dict[str, Any]] = []
        values: dict[str, Any] = {}
        validators = cls._validators
        try:
            for item in _dataclass_fields(cls):
                raw = data.get(item.name, _MISSING)
                if raw is _MISSING:
                    resolved = _resolve_missing_field(item, errors)
                    if resolved is not _MISSING:
                        values[item.name] = resolved
                    continue
                validator = validators.get(item.name)
                values[item.name] = (
                    validator(raw, (item.name,), errors) if validator else raw
                )
        except RecursionError as exc:
            raise ValidationError(
                [_make_error((), "Payload nesting exceeds limit", "recursion_error")]
            ) from exc
        if errors:
            raise ValidationError(errors)
        return _construct_validated(cls, values)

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
                [_make_error((), "Payload nesting exceeds limit", "recursion_error")]
            ) from exc


class RunType(str, Enum):
    COLLECTION = "collection"
    TEST = "test"


class InsoStatus(str, Enum):
    # TAP status value, not a credential.
    PASS = "PASS"  # nosec B105
    FAIL = "FAIL"
    SKIP = "SKIP"


_INSO_STATUS_BY_VALUE: dict[str, InsoStatus] = {
    status.value: status for status in InsoStatus
}


def _resolve_inso_status(raw: Any) -> Optional[InsoStatus]:
    if type(raw) is InsoStatus:
        return raw
    if type(raw) is str:
        return _INSO_STATUS_BY_VALUE.get(raw)
    return None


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
        _FIELD_STATUS: _make_enum_validator(InsoStatus),
        _FIELD_DESCRIPTION: _strict_str,
        _FIELD_MESSAGE: _optional_str,
        _FIELD_DURATION_SECONDS: _optional_nonneg_float,
        _FIELD_EXECUTION_ID: _optional_strict_int,
    }

    def __post_init__(self) -> None:
        if (
            type(self) is InsoResult
            and type(self.id) is int
            and type(self.status) is InsoStatus
            and type(self.description) is str
            and _is_opt_str(self.message)
            and _is_opt_nonneg_float(self.duration_seconds)
            and _is_opt_int(self.execution_id)
        ):
            return
        super(InsoResult, self).__post_init__()

    @classmethod
    def model_validate(cls, data: Any) -> "InsoResult":
        if type(data) is cls:
            return data
        if cls is InsoResult and type(data) is dict:
            raw_id = data.get("id", _MISSING)
            status = _resolve_inso_status(data.get(_FIELD_STATUS, _MISSING))
            desc = data.get(_FIELD_DESCRIPTION, _MISSING)
            msg = data.get(_FIELD_MESSAGE)
            dur = data.get(_FIELD_DURATION_SECONDS)
            exec_id = data.get(_FIELD_EXECUTION_ID)
            if (
                type(raw_id) is int
                and status is not None
                and type(desc) is str
                and _is_opt_str(msg)
                and _is_opt_nonneg_float(dur)
                and _is_opt_int(exec_id)
            ):
                instance = object.__new__(cls)
                instance.id = raw_id
                instance.status = status
                instance.description = desc
                instance.message = msg
                instance.duration_seconds = dur
                instance.execution_id = exec_id
                return instance
        return super(InsoResult, cls).model_validate(data)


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
        _FIELD_REQUEST_ID: _optional_str,
        "name": _strict_str,
        _FIELD_ITERATION: _optional_nonneg_int,
        _FIELD_STATUS_CODE: _optional_strict_int,
        _FIELD_STATUS: _optional_str,
        _FIELD_DURATION_SECONDS: _optional_nonneg_float,
        _FIELD_HEADERS: _str_dict,
    }

    def __post_init__(self) -> None:
        if (
            type(self) is RequestExecution
            and type(self.id) is int
            and _is_opt_str(self.request_id)
            and type(self.name) is str
            and _is_opt_nonneg_int(self.iteration)
            and _is_opt_int(self.status_code)
            and _is_opt_str(self.status)
            and _is_opt_nonneg_float(self.duration_seconds)
            and _is_str_dict(self.headers)
        ):
            return
        super(RequestExecution, self).__post_init__()

    @classmethod
    def model_validate(cls, data: Any) -> "RequestExecution":
        if type(data) is cls:
            return data
        if cls is RequestExecution and type(data) is dict:
            raw_id = data.get("id", _MISSING)
            req_id = data.get(_FIELD_REQUEST_ID)
            name = data.get("name", _MISSING)
            iteration = data.get(_FIELD_ITERATION)
            status_code = data.get(_FIELD_STATUS_CODE)
            status = data.get(_FIELD_STATUS)
            dur = data.get(_FIELD_DURATION_SECONDS)
            raw_headers = data.get(_FIELD_HEADERS, _MISSING)
            headers = {} if raw_headers is _MISSING else raw_headers
            if (
                type(raw_id) is int
                and _is_opt_str(req_id)
                and type(name) is str
                and _is_opt_nonneg_int(iteration)
                and _is_opt_int(status_code)
                and _is_opt_str(status)
                and _is_opt_nonneg_float(dur)
                and _is_str_dict(headers)
            ):
                instance = object.__new__(cls)
                instance.id = raw_id
                instance.request_id = req_id
                instance.name = name
                instance.iteration = iteration
                instance.status_code = status_code
                instance.status = status
                instance.duration_seconds = dur
                instance.headers = headers if raw_headers is _MISSING else dict(headers)
                return instance
        return super(RequestExecution, cls).model_validate(data)


@dataclass(kw_only=True, slots=True)
class RunError(DataModel):
    kind: Literal["execution", "timeout", "protocol"]
    message: str

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        "kind": _make_literal_str_validator(_RUN_ERROR_KINDS),
        _FIELD_MESSAGE: _strict_str,
    }


def _typed_schema(
    schema_type: str, title: str, default: Any = _MISSING
) -> dict[str, Any]:
    spec: dict[str, Any] = {_KEY_TITLE: title, _KEY_TYPE: schema_type}
    if default is not _MISSING:
        spec[_KEY_DEFAULT] = default
    return spec


def _nullable_schema(
    inner: dict[str, Any], title: Optional[str] = None
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        _KEY_ANY_OF: [inner, {_KEY_TYPE: _TYPE_NULL}],
        _KEY_DEFAULT: None,
    }
    if title is not None:
        spec[_KEY_TITLE] = title
    return spec


def _nonneg_number_schema(title: str) -> dict[str, Any]:
    return _nullable_schema({_KEY_MINIMUM: 0, _KEY_TYPE: _TYPE_NUMBER}, title)


def _ref_schema(name: str) -> dict[str, Any]:
    return {_KEY_REF: f"#/$defs/{name}"}


def _enum_def(title: str, values: list[str]) -> dict[str, Any]:
    return {_KEY_ENUM: values, _KEY_TITLE: title, _KEY_TYPE: _TYPE_STRING}


def _report_json_defs() -> dict[str, Any]:
    return {
        _DEF_INSO_RESULT: {
            _KEY_PROPERTIES: {
                "id": _typed_schema(_TYPE_INTEGER, "Id"),
                _FIELD_STATUS: _ref_schema(_DEF_INSO_STATUS),
                _FIELD_DESCRIPTION: _typed_schema(_TYPE_STRING, "Description"),
                _FIELD_MESSAGE: _nullable_schema(
                    {_KEY_TYPE: _TYPE_STRING}, _TITLE_MESSAGE
                ),
                _FIELD_DURATION_SECONDS: _nonneg_number_schema(_TITLE_DURATION_SECONDS),
                _FIELD_EXECUTION_ID: _nullable_schema(
                    {_KEY_TYPE: _TYPE_INTEGER}, "Execution Id"
                ),
            },
            _KEY_REQUIRED: ["id", _FIELD_STATUS, _FIELD_DESCRIPTION],
            _KEY_TITLE: _DEF_INSO_RESULT,
            _KEY_TYPE: _TYPE_OBJECT,
        },
        _DEF_INSO_STATUS: _enum_def(
            _DEF_INSO_STATUS, [status.value for status in InsoStatus]
        ),
        _DEF_REQUEST_EXECUTION: {
            _KEY_PROPERTIES: {
                "id": _typed_schema(_TYPE_INTEGER, "Id"),
                _FIELD_REQUEST_ID: _nullable_schema(
                    {_KEY_TYPE: _TYPE_STRING}, "Request Id"
                ),
                "name": _typed_schema(_TYPE_STRING, "Name"),
                _FIELD_ITERATION: _nullable_schema(
                    {_KEY_MINIMUM: 0, _KEY_TYPE: _TYPE_INTEGER}, "Iteration"
                ),
                _FIELD_STATUS_CODE: _nullable_schema(
                    {_KEY_TYPE: _TYPE_INTEGER}, "Status Code"
                ),
                _FIELD_STATUS: _nullable_schema({_KEY_TYPE: _TYPE_STRING}, "Status"),
                _FIELD_DURATION_SECONDS: _nonneg_number_schema(_TITLE_DURATION_SECONDS),
                _FIELD_HEADERS: {
                    "additionalProperties": {_KEY_TYPE: _TYPE_STRING},
                    _KEY_TITLE: "Headers",
                    _KEY_TYPE: _TYPE_OBJECT,
                },
            },
            _KEY_REQUIRED: ["id", "name"],
            _KEY_TITLE: _DEF_REQUEST_EXECUTION,
            _KEY_TYPE: _TYPE_OBJECT,
        },
        _DEF_RUN_ERROR: {
            _KEY_PROPERTIES: {
                "kind": _enum_def(
                    "Kind", [_KIND_EXECUTION, _KIND_TIMEOUT, _KIND_PROTOCOL]
                ),
                _FIELD_MESSAGE: _typed_schema(_TYPE_STRING, _TITLE_MESSAGE),
            },
            _KEY_REQUIRED: ["kind", _FIELD_MESSAGE],
            _KEY_TITLE: _DEF_RUN_ERROR,
            _KEY_TYPE: _TYPE_OBJECT,
        },
        _DEF_RUN_TYPE: _enum_def(
            _DEF_RUN_TYPE, [run_type.value for run_type in RunType]
        ),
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
        "schema_version": _schema_version_validator,
        "run_type": _make_enum_validator(RunType),
        "target_name": _optional_str,
        "raw_output": _optional_str,
        _FIELD_DURATION_SECONDS: _optional_nonneg_float,
        "tap_version": _strict_int,
        "plan_start": _strict_int,
        _FIELD_PLAN_END: _strict_int,
        "results": _make_model_list_validator(InsoResult),
        "executions": _make_model_list_validator(RequestExecution),
        "source": _make_literal_str_validator(_REPORT_SOURCES),
        "complete": _strict_bool,
        "run_error": _optional_run_error,
    }

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "$defs": _report_json_defs(),
            _KEY_PROPERTIES: {
                "schema_version": {
                    "const": 1,
                    _KEY_DEFAULT: 1,
                    _KEY_TITLE: "Schema Version",
                    _KEY_TYPE: _TYPE_INTEGER,
                },
                "run_type": {
                    **_ref_schema(_DEF_RUN_TYPE),
                    _KEY_DEFAULT: RunType.COLLECTION.value,
                },
                "target_name": _nullable_schema(
                    {_KEY_TYPE: _TYPE_STRING}, "Target Name"
                ),
                "raw_output": _nullable_schema({_KEY_TYPE: _TYPE_STRING}, "Raw Output"),
                _FIELD_DURATION_SECONDS: _nonneg_number_schema(_TITLE_DURATION_SECONDS),
                "tap_version": _typed_schema(_TYPE_INTEGER, "Tap Version", 13),
                "plan_start": _typed_schema(_TYPE_INTEGER, "Plan Start", 1),
                _FIELD_PLAN_END: _typed_schema(_TYPE_INTEGER, "Plan End"),
                "results": {
                    "items": _ref_schema(_DEF_INSO_RESULT),
                    _KEY_TITLE: "Results",
                    _KEY_TYPE: _TYPE_ARRAY,
                },
                "executions": {
                    "items": _ref_schema(_DEF_REQUEST_EXECUTION),
                    _KEY_TITLE: "Executions",
                    _KEY_TYPE: _TYPE_ARRAY,
                },
                "source": {
                    _KEY_DEFAULT: "tap",
                    _KEY_ENUM: [_SOURCE_NATIVE, "tap"],
                    _KEY_TITLE: "Source",
                    _KEY_TYPE: _TYPE_STRING,
                },
                "complete": _typed_schema(_TYPE_BOOLEAN, "Complete", True),
                "run_error": _nullable_schema(_ref_schema(_DEF_RUN_ERROR)),
            },
            _KEY_REQUIRED: [_FIELD_PLAN_END],
            _KEY_TITLE: "InsoRunReport",
            _KEY_TYPE: _TYPE_OBJECT,
        }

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
    "identifier": _optional_str,
    "environment": _optional_str,
    "request_timeout": _make_opt_int_validator(0),
    "bail": _strict_bool,
    "disable_cert_validation": _strict_bool,
    "https_proxy": _optional_str,
    "http_proxy": _optional_str,
    "no_proxy": _optional_str,
    "data_folders": _optional_str_list,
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
        "request_name_pattern": _optional_str,
        "item": _optional_str_list,
        "globals": _optional_str,
        "delay_request": _make_opt_int_validator(0),
        "env_var": _env_var_validator,
        "iteration_count": _make_opt_int_validator(1),
        "iteration_data": _optional_str,
        "capture_response_headers": _str_list,
    }


@dataclass(kw_only=True)
class InsoTestOptions(_InsoOptions):
    test_name_pattern: Optional[str] = None
    keep_file: bool = False

    _validators: ClassVar[Mapping[str, _FieldValidator]] = {
        **_COMMON_OPTION_VALIDATORS,
        "test_name_pattern": _optional_str,
        "keep_file": _strict_bool,
    }
