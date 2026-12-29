import pytest
from insomnia_run.models import (
    InsoCollectionOptions,
    InsoResult,
    InsoRunReport,
    InsoStatus,
    InsoTestOptions,
    RequestExecution,
    RunError,
    RunType,
    ValidationError,
)


class TestRunTypeEnum:
    def test_collection_value(self):
        assert RunType.COLLECTION.value == "collection"

    def test_test_value(self):
        assert RunType.TEST.value == "test"

    def test_is_string_enum(self):
        assert isinstance(RunType.COLLECTION, str)
        assert RunType.COLLECTION == "collection"


class TestInsoStatusEnum:
    def test_pass_value(self):
        assert InsoStatus.PASS.value == "PASS"

    def test_fail_value(self):
        assert InsoStatus.FAIL.value == "FAIL"

    def test_skip_value(self):
        assert InsoStatus.SKIP.value == "SKIP"


class TestInsoResult:
    def test_create_passing_result(self):
        result = InsoResult(id=1, status=InsoStatus.PASS, description="Test passed")
        assert result.id == 1
        assert result.status == InsoStatus.PASS
        assert result.description == "Test passed"

    def test_create_failing_result(self):
        result = InsoResult(id=2, status=InsoStatus.FAIL, description="Test failed")
        assert result.status == InsoStatus.FAIL


class TestInsoRunReport:
    def test_empty_report(self):
        report = InsoRunReport(plan_end=0)
        assert report.total_tests == 0
        assert report.passed_count == 0
        assert report.failed_count == 0
        assert report.skipped_count == 0
        assert report.success_rate == pytest.approx(0.0)

    def test_all_passing_report(self):
        report = InsoRunReport(
            plan_end=3,
            results=[
                InsoResult(id=1, status=InsoStatus.PASS, description="Test 1"),
                InsoResult(id=2, status=InsoStatus.PASS, description="Test 2"),
                InsoResult(id=3, status=InsoStatus.PASS, description="Test 3"),
            ],
        )
        assert report.total_tests == 3
        assert report.passed_count == 3
        assert report.failed_count == 0
        assert report.success_rate == pytest.approx(100.0)

    def test_mixed_results_report(self):
        report = InsoRunReport(
            plan_end=4,
            results=[
                InsoResult(id=1, status=InsoStatus.PASS, description="Pass 1"),
                InsoResult(id=2, status=InsoStatus.FAIL, description="Fail 1"),
                InsoResult(id=3, status=InsoStatus.PASS, description="Pass 2"),
                InsoResult(id=4, status=InsoStatus.SKIP, description="Skip 1"),
            ],
        )
        assert report.total_tests == 4
        assert report.passed_count == 2
        assert report.failed_count == 1
        assert report.skipped_count == 1
        assert report.success_rate == pytest.approx(50.0)

    def test_default_run_type(self):
        report = InsoRunReport(plan_end=0)
        assert report.run_type == RunType.COLLECTION

    def test_custom_run_type(self):
        report = InsoRunReport(plan_end=0, run_type=RunType.TEST)
        assert report.run_type == RunType.TEST

    def test_default_tap_version(self):
        report = InsoRunReport(plan_end=0)
        assert report.tap_version == 13


class TestInsoCollectionOptions:
    def test_minimal_options(self):
        options = InsoCollectionOptions(working_dir="/path/to/insomnia")
        assert options.working_dir == "/path/to/insomnia"
        assert options.identifier is None
        assert options.environment is None
        assert options.bail is False

    def test_full_options(self):
        options = InsoCollectionOptions(
            working_dir="/path/to/insomnia",
            identifier="My Collection",
            environment="Production",
            request_name_pattern=".*",
            item=["req_001", "req_002"],
            globals="globals.json",
            delay_request=100,
            request_timeout=30000,
            env_var={"API_KEY": "secret"},
            iteration_count=5,
            iteration_data="data.csv",
            bail=True,
            disable_cert_validation=True,
            https_proxy="https://proxy:8080",
            http_proxy="https://proxy:8080",
            no_proxy="localhost,127.0.0.1",
            data_folders=["./data", "/home/user/data"],
            verbose=True,
        )
        assert options.identifier == "My Collection"
        assert options.bail is True
        assert options.env_var["API_KEY"] == "secret"
        assert len(options.item) == 2


class TestInsoTestOptions:
    def test_minimal_options(self):
        options = InsoTestOptions(working_dir="/path/to/insomnia")
        assert options.working_dir == "/path/to/insomnia"
        assert options.keep_file is False

    def test_full_options(self):
        options = InsoTestOptions(
            working_dir="/path/to/insomnia",
            identifier="My Test Suite",
            environment="Staging",
            test_name_pattern=".*login.*",
            bail=True,
            keep_file=True,
            request_timeout=60000,
            disable_cert_validation=True,
            https_proxy="https://proxy:8080",
            http_proxy="https://proxy:8080",
            no_proxy="localhost",
            data_folders=["/data"],
            verbose=True,
        )
        assert options.test_name_pattern == ".*login.*"
        assert options.keep_file is True


@pytest.mark.parametrize("count", [0, -1])
def test_collection_iteration_count_must_be_positive(count):
    with pytest.raises(ValidationError):
        InsoCollectionOptions(working_dir="fixture", iteration_count=count)


@pytest.mark.parametrize("model", [InsoCollectionOptions, InsoTestOptions])
@pytest.mark.parametrize(
    "field,value",
    [("execution_timeout", 0), ("execution_timeout", -1), ("request_timeout", -1)],
)
def test_run_options_reject_invalid_numeric_limits(model, field, value):
    with pytest.raises(ValidationError):
        model(working_dir="fixture", **{field: value})


def test_collection_delay_cannot_be_negative():
    with pytest.raises(ValidationError):
        InsoCollectionOptions(working_dir="fixture", delay_request=-1)


@pytest.mark.parametrize("bad_int", [True, False, "1_000", "١٢٣", "12.0", "12\n"])
def test_options_reject_bool_and_non_ascii_int_strings(bad_int):
    with pytest.raises(ValidationError):
        InsoCollectionOptions.model_validate(
            {"working_dir": "fixture", "execution_timeout": bad_int}
        )


def test_options_accept_ascii_signed_int_strings():
    opts = InsoCollectionOptions.model_validate(
        {
            "working_dir": "fixture",
            "execution_timeout": "+30",
            "request_timeout": "0",
            "delay_request": "250",
            "iteration_count": "3",
        }
    )
    assert opts.execution_timeout == 30
    assert opts.request_timeout == 0
    assert opts.delay_request == 250
    assert opts.iteration_count == 3


@pytest.mark.parametrize(
    "bad_duration", [float("nan"), float("inf"), -0.1, True, "1.0"]
)
def test_duration_seconds_rejects_invalid_values(bad_duration):
    with pytest.raises(ValidationError):
        InsoResult(
            id=1,
            status=InsoStatus.PASS,
            description="check",
            duration_seconds=bad_duration,
        )


def test_strict_int_fields_reject_booleans():
    with pytest.raises(ValidationError):
        InsoRunReport(plan_end=True)
    with pytest.raises(ValidationError):
        InsoRunReport(plan_end=0, schema_version=True)
    with pytest.raises(ValidationError):
        InsoResult(id=False, status=InsoStatus.PASS, description="check")
    with pytest.raises(ValidationError):
        RequestExecution(id=1, name="req", iteration=True)


def test_validation_error_collects_multiple_fields_without_leaking_secrets():
    secret = "TOP_SECRET_VALUE_98765"
    with pytest.raises(ValidationError) as exc_info:
        InsoCollectionOptions.model_validate(
            {
                "working_dir": "fixture",
                "execution_timeout": secret,
                "request_timeout": secret,
            }
        )
    error = exc_info.value
    assert secret not in str(error)
    assert secret not in repr(error.errors(include_input=True))
    assert secret not in repr(error.errors(include_input=False))
    locs = {issue["loc"][0] for issue in error.errors(include_input=False)}
    assert locs == {"execution_timeout", "request_timeout"}


def test_model_helpers_round_trip_copy_and_recursion_error():
    report = InsoRunReport(
        plan_end=1,
        target_name="api",
        results=[InsoResult(id=1, status=InsoStatus.PASS, description="ok")],
        run_error=RunError(kind="protocol", message="incomplete"),
    )
    assert set(InsoRunReport.model_fields) >= {"plan_end", "results", "run_error"}
    dumped = report.model_dump(exclude={"target_name"})
    assert "target_name" not in dumped
    assert dumped["run_type"] is RunType.COLLECTION
    copied = report.model_copy(update={"target_name": "copy"}, deep=True)
    assert copied.target_name == "copy"
    assert report.target_name == "api"
    assert copied.results is not report.results
    assert InsoRunReport.model_validate_json(report.model_dump_json()) == report

    nested = "[" * 2000 + "]" * 2000
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate_json(nested)


def test_runtime_modules_do_not_import_pydantic():
    import subprocess
    import sys

    code = (
        "import sys; "
        "import insomnia_run.models, insomnia_run.native, insomnia_run.privacy, insomnia_run.publication; "
        "assert 'pydantic' not in sys.modules, [k for k in sys.modules if 'pydantic' in k]"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_huge_integers_and_digit_strings_raise_validation_error():
    with pytest.raises(ValidationError):
        InsoResult(
            id=1,
            status=InsoStatus.PASS,
            description="check",
            duration_seconds=10**400,
        )
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate_json(
            '{"plan_end": 0, "duration_seconds": ' + "9" * 400 + "}"
        )
    with pytest.raises(ValidationError) as exc_info:
        InsoCollectionOptions.model_validate(
            {"working_dir": "fixture", "execution_timeout": "9" * 5000}
        )
    assert exc_info.value.errors(include_input=False)[0]["type"] == "int_parsing_size"


def test_dict_keys_are_never_echoed_in_validation_error():
    secret_key = "TOP_SECRET_KEY_98765"
    with pytest.raises(ValidationError) as exc_headers:
        RequestExecution.model_validate(
            {"id": 1, "name": "req", "headers": {secret_key: 123}}
        )
    assert secret_key not in str(exc_headers.value)
    assert secret_key not in repr(exc_headers.value.errors(include_input=False))

    with pytest.raises(ValidationError) as exc_env:
        InsoCollectionOptions.model_validate(
            {"working_dir": "fixture", "env_var": {secret_key: 123}}
        )
    assert secret_key not in str(exc_env.value)
    assert secret_key not in repr(exc_env.value.errors(include_input=False))


def test_fast_path_does_not_bypass_subclass_validation():
    from dataclasses import dataclass
    from typing import Any, ClassVar
    from insomnia_run.models import _strict_int

    @dataclass(kw_only=True)
    class SubResult(InsoResult):
        extra: int = 0
        _validators: ClassVar = {**InsoResult._validators, "extra": _strict_int}

    bad_extra: Any = "bad"
    with pytest.raises(ValidationError):
        SubResult(id=1, status=InsoStatus.PASS, description="x", extra=bad_extra)
    parsed = SubResult.model_validate(
        {"id": 1, "status": "PASS", "description": "x", "extra": 42}
    )
    assert parsed.extra == 42


def test_validator_edge_cases_and_cyclic_dict():
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate("not-a-dict")
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate(
            {"results": "bad", "executions": "bad", "run_error": "bad"}
        )
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate(
            {
                "plan_end": 0,
                "results": [{"id": "bad", "status": "NOPE", "description": 1}],
                "executions": [{"id": 1, "name": "req", "iteration": -1}],
                "run_error": {"kind": "bad", "message": 1},
                "source": "bad",
                "run_type": "bad",
                "complete": "yes",
            }
        )
    with pytest.raises(ValidationError):
        InsoCollectionOptions.model_validate(
            {
                "working_dir": "fixture",
                "data_folders": [123],
                "item": "bad",
                "env_var": 42,
            }
        )
    assert (
        RequestExecution(id=1, name="req", duration_seconds=2).duration_seconds == 2.0
    )
    assert (
        InsoResult(
            id=1, status=InsoStatus.PASS, description="x", duration_seconds=0
        ).duration_seconds
        == 0.0
    )
    cyclic: dict = {"plan_end": 0}
    cyclic["results"] = [cyclic]
    with pytest.raises(ValidationError):
        InsoRunReport.model_validate(cyclic)


def test_integral_finite_floats_are_accepted_for_report_integers():
    report = InsoRunReport.model_validate_json(
        '{"schema_version": 1.0, "plan_end": 0.0, "tap_version": 13.0, "executions": [{"id": 1.0, "name": "req", "iteration": 2.0, "status_code": 200.0}], "results": [{"id": 1.0, "status": "PASS", "description": "ok", "execution_id": 1.0}]}'
    )
    assert report.schema_version == 1
    assert type(report.schema_version) is int
    assert report.plan_end == 0
    assert type(report.plan_end) is int
    assert report.tap_version == 13
    assert report.executions[0].iteration == 2
    assert type(report.executions[0].iteration) is int
    assert report.executions[0].status_code == 200
    assert report.results[0].execution_id == 1

    for bad in (1.5, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValidationError):
            InsoRunReport.model_validate({"plan_end": bad})
    for bad_version in (True, False, 1.5, 2.0, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            InsoRunReport.model_validate({"plan_end": 0, "schema_version": bad_version})
    with pytest.raises(ValidationError):
        RequestExecution.model_validate({"id": 1, "name": "req", "iteration": -1.0})
    with pytest.raises(ValidationError) as exc_info:
        InsoRunReport.model_validate_json('{"secret": "TOP_SECRET_JSON"')
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "TOP_SECRET_JSON" not in repr(exc_info.value)


def test_in_place_validator_mutation_invalidates_plan_cache():
    from dataclasses import dataclass
    from typing import Any, ClassVar
    from insomnia_run.models import DataModel, _strict_int, _strict_str

    @dataclass(kw_only=True)
    class Payload(DataModel):
        value: Any
        _validators: ClassVar[dict[str, Any]] = {"value": _strict_str}

    assert Payload(value="ok").value == "ok"
    assert Payload.model_validate({"value": "ok"}).value == "ok"

    Payload._validators["value"] = _strict_int
    with pytest.raises(ValidationError):
        Payload(value="bad")
    with pytest.raises(ValidationError):
        Payload.model_validate({"value": "bad"})
    assert Payload.model_validate({"value": 7}).value == 7


def test_schema_generator_handles_forward_refs_and_nested_optionals():
    from dataclasses import dataclass, field
    from typing import Optional
    from insomnia_run.models import _object_schema

    @dataclass(kw_only=True)
    class TreeReport(InsoRunReport):
        child: Optional["TreeReport"] = None
        scores: list[Optional[int]] = field(default_factory=list)
        mapping: dict[str, Optional[float]] = field(default_factory=dict)

    defs: dict = {}
    schema = _object_schema(TreeReport, defs)
    assert schema["properties"]["child"]["anyOf"][0] == {"$ref": "#/$defs/TreeReport"}
    assert schema["properties"]["scores"]["items"] == {
        "anyOf": [{"type": "integer"}, {"type": "null"}]
    }
    assert schema["properties"]["mapping"]["additionalProperties"] == {
        "anyOf": [{"type": "number"}, {"type": "null"}]
    }
    assert "TreeReport" in defs
