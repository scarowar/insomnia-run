from dataclasses import MISSING, dataclass, field, fields
from enum import Enum
import json
from pathlib import Path
from types import UnionType
from typing import Any, Literal, Optional, Union, get_args, get_origin, get_type_hints

from insomnia_run.models import DataModel, InsoRunReport


ROOT = Path(__file__).resolve().parents[1]
_TYPE_STR = "string"
_TYPE_INT = "integer"
_TYPE_OBJ = "object"
_TYPE_NULL = "null"
_KEY_TYPE = "type"
_KEY_TITLE = "title"
_KEY_DEFAULT = "default"
_KEY_REF = "$ref"
_KEY_ANY_OF = "anyOf"
_KEY_PROPS = "properties"
_TYPE_MAP = {
    int: _TYPE_INT,
    str: _TYPE_STR,
    bool: "boolean",
    float: "number",
    type(None): _TYPE_NULL,
}
_NONNEG_FIELDS = frozenset({"duration_seconds", "iteration"})
_REPORT_DEFS_ORDER = (
    "InsoResult",
    "InsoStatus",
    "RequestExecution",
    "RunError",
    "RunType",
)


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
    if name not in defs:
        if issubclass(tp, Enum):
            defs[name] = {
                "enum": [m.value for m in tp],
                _KEY_TITLE: name,
                _KEY_TYPE: _TYPE_STR,
            }
        else:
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
    return {_KEY_ANY_OF: branches}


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
    branches = spec.get(_KEY_ANY_OF)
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
        spec[_KEY_TITLE] = item.name.replace("_", " ").title()
    if item.default is not MISSING:
        spec[_KEY_DEFAULT] = (
            item.default.value if isinstance(item.default, Enum) else item.default
        )
    return spec


def _object_schema(cls: type[Any], defs: dict[str, Any]) -> dict[str, Any]:
    flds = fields(cls)
    hints = get_type_hints(cls, localns={cls.__name__: cls})
    return {
        _KEY_PROPS: {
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


def _model_json_schema(cls: type[Any]) -> dict[str, Any]:
    defs: dict[str, Any] = {}
    root = _object_schema(cls, defs)
    ordered = {k: defs[k] for k in _REPORT_DEFS_ORDER if k in defs}
    for key, value in defs.items():
        ordered.setdefault(key, value)
    return {"$defs": ordered, **root}


def test_published_schema_matches_the_actual_public_model():
    schema = json.loads((ROOT / "schemas/report-v1.schema.json").read_text())
    assert schema.pop("$schema") == "https://json-schema.org/draft/2020-12/schema"
    schema.pop("$id")
    assert schema == _model_json_schema(InsoRunReport)


def test_published_example_is_a_valid_report():
    report = InsoRunReport.model_validate_json(
        (ROOT / "schemas/examples/failed-collection.json").read_text()
    )
    assert report.schema_version == 1
    assert report.exit_code == 1
    assert report.request_count == 1


def test_schema_generator_handles_forward_refs_and_nested_optionals():
    @dataclass(kw_only=True)
    class TreeReport(InsoRunReport):
        child: Optional["TreeReport"] = None
        scores: list[Optional[int]] = field(default_factory=list)
        mapping: dict[str, Optional[float]] = field(default_factory=dict)

    defs: dict[str, Any] = {}
    schema = _object_schema(TreeReport, defs)
    assert schema[_KEY_PROPS]["child"][_KEY_ANY_OF][0] == {
        _KEY_REF: "#/$defs/TreeReport"
    }
    assert schema[_KEY_PROPS]["scores"]["items"] == {
        _KEY_ANY_OF: [{_KEY_TYPE: _TYPE_INT}, {_KEY_TYPE: _TYPE_NULL}]
    }
    assert schema[_KEY_PROPS]["mapping"]["additionalProperties"] == {
        _KEY_ANY_OF: [{_KEY_TYPE: "number"}, {_KEY_TYPE: _TYPE_NULL}]
    }
    assert "TreeReport" in defs
