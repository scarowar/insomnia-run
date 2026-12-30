import base64
import json
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import quote, quote_plus, unquote, urlsplit

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from insomnia_run.models import (
    DataModel,
    InsoCollectionOptions,
    InsoResult,
    InsoRunReport,
    InsoStatus,
)
from insomnia_run.privacy import (
    Redactor,
    escape_workflow_command,
    mask_commands,
    proxy_credentials,
)


def test_known_values_are_replaced_longest_first_without_redacting_the_marker():
    redactor = Redactor(["a", "alphabet", "", "a"])
    assert redactor.redact("alphabet a z") == "[REDACTED] [REDACTED] z"


@pytest.mark.parametrize("value", ["R", "[", "REDACTED"])
def test_short_known_values_do_not_corrupt_redaction_marker(value):
    assert Redactor([value]).redact("Authorization: Bearer private") == (
        "Authorization: [REDACTED]"
    )


@pytest.mark.parametrize("encode", [quote, quote_plus, lambda s: json.dumps(s)[1:-1]])
def test_encoded_known_values(encode):
    value = 'hello /+?"\nworld'
    assert redactor_free(Redactor([value]).redact(encode(value)), encode(value))


def redactor_free(text, secret):
    return secret not in text and "[REDACTED]" in text


def test_percent_decoded_supplied_values_and_percent_encoding_case():
    redactor = Redactor(["word%2Fwith%20space"])
    assert redactor.redact("word/with space word%2fwith%20space") == (
        "[REDACTED] [REDACTED]"
    )


def test_base64_known_values_and_decoded_input():
    value = "synthetic value!"
    encoded = base64.b64encode(value.encode()).decode()
    assert Redactor([value]).redact(encoded) == "[REDACTED]"
    assert Redactor([encoded]).redact(value) == "[REDACTED]"


@pytest.mark.parametrize(
    "env_vars",
    [["NAME=private=value", "EMPTY=", "no-assignment"], {"NAME": "private=value"}],
)
def test_environment_values_do_not_require_secret_looking_names(env_vars):
    assert Redactor(env_vars=env_vars).redact("private=value") == "[REDACTED]"


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("https://user:credential@example.test/path", "user:credential"),
        ("proxy http://user:credential@proxy.test:8080/", "credential"),
        ("https://example.test/?access_token=private&ok=yes", "private"),
        ("https://example.test/?API%5FKEY=private&ok=yes", "private"),
        ("https://example.test/?X-Amz-Signature=private&ok=yes", "private"),
        ("Authorization: Bearer private\nContent-Type: text/plain", "private"),
        ("proxy-authorization: Basic private\r\n", "private"),
        ('{"X-API-Key": "private"}', "private"),
        ('{"password": "private"}', "private"),
        ("Cookie: session=private; other=value\n", "private"),
        ("Set-Cookie: session=private; HttpOnly\n", "private"),
        ("client_secret=private next", "private"),
    ],
)
def test_credential_patterns_are_removed_without_known_values(text, hidden):
    result = Redactor().redact(text)
    assert hidden not in result
    assert "[REDACTED]" in result


def test_normal_urls_and_text_remain_readable():
    text = "GET https://example.test/path?limit=5&name=alice returned 200"
    assert Redactor().redact(text) == text


def test_redacted_report_is_a_separate_model_with_status_preserved():
    report = InsoRunReport(
        target_name="private",
        raw_output="private",
        plan_end=1,
        results=[InsoResult(id=1, status=InsoStatus.FAIL, description="private")],
    )
    redacted = Redactor(["private", "FAIL"]).redact_report(report)
    assert type(redacted) is type(report)
    assert redacted.target_name == "[REDACTED]"
    assert redacted.raw_output == "[REDACTED]"
    assert redacted.results[0].description == "[REDACTED]"
    assert redacted.results[0].status is InsoStatus.FAIL
    assert report.results[0].description == "private"


def test_recursion_covers_nested_public_fields_and_preserves_schema_keys():
    class Status(str, Enum):
        OK = "ok"

    @dataclass(kw_only=True)
    class Report(DataModel):
        details: list[dict] = field(default_factory=list)
        status: Status = Status.OK

    report = Report(details=[{"private": ["private", None, 3, ("private",)]}])
    copy = Redactor(["private", "ok"]).redact_report(report)
    assert copy.details == [{"[REDACTED]": ["[REDACTED]", None, 3, ("[REDACTED]",)]}]
    assert copy.status is Status.OK
    assert report.details[0]["private"][0] == "private"


def test_header_dictionary_credentials_are_redacted_without_known_values():
    @dataclass(kw_only=True)
    class Report(DataModel):
        headers: dict[str, str]

    report = Report(headers={"Authorization": "private", "X-Request-ID": "request"})
    copy = Redactor().redact_report(report)
    assert copy.headers == {"Authorization": "[REDACTED]", "X-Request-ID": "request"}


def test_literal_schema_discriminators_are_not_corrupted_by_known_values():
    from typing import Literal

    @dataclass(kw_only=True)
    class Report(DataModel):
        source: Literal["native", "tap"] = "native"
        message: str

    report = Report(message="native")
    copy = Redactor(["native"]).redact_report(report)
    assert copy.source == "native"
    assert copy.message == "[REDACTED]"
    assert Report.model_validate_json(copy.model_dump_json()) == copy


def test_generic_dataclass_literal_detection_ignores_builtin_names():
    from typing import Literal

    @dataclass(kw_only=True)
    class CustomSecret(DataModel):
        source: str
        kind: str
        other: str

    @dataclass(kw_only=True)
    class CustomLit(DataModel):
        mode: Literal["token"] = "token"

    redacted = Redactor(["supersecret"]).redact_report(
        CustomSecret(
            source="Bearer supersecret", kind="token=supersecret", other="supersecret"
        )
    )
    assert redacted.source == "Bearer [REDACTED]"
    assert redacted.kind == "token=[REDACTED]"
    assert redacted.other == "[REDACTED]"

    lit = Redactor(["token"]).redact_report(CustomLit())
    assert lit.mode == "token"


def test_builtin_literal_fields_match_model_annotations():
    from dataclasses import fields
    from typing import Literal, get_origin, get_type_hints
    from insomnia_run import models
    from insomnia_run.privacy import _BUILTIN_LITERAL_FIELDS

    for cls in (
        models.InsoRunReport,
        models.RunError,
        models.InsoResult,
        models.RequestExecution,
    ):
        hints = get_type_hints(cls)
        actual = frozenset(
            item.name
            for item in fields(cls)
            if get_origin(hints.get(item.name, item.type)) is Literal
        )
        assert _BUILTIN_LITERAL_FIELDS[(cls.__module__, cls.__qualname__)] == actual


def test_workflow_masks_escape_command_injection_and_ignore_empty_values():
    value = "first%\r\n::error::injected"
    assert escape_workflow_command(value) == "first%25%0D%0A::error::injected"
    assert mask_commands([value, "", value]) == [
        "::add-mask::first%25%0D%0A::error::injected"
    ]


def test_known_url_secret_is_matched_before_credential_pattern_changes():
    value = "https://example.test/resource?token=token-value&customer=private-customer"
    assert Redactor([value]).redact(value) == "[REDACTED]"


def test_known_value_inside_a_credential_key_does_not_disable_redaction():
    value = Redactor(env_vars=["MODE=api"]).redact("api_key=private-credential")
    assert "private-credential" not in value


def test_overlapping_known_values_are_fully_redacted():
    redactor = Redactor(["prefix-shared", "shared-PRIVATE_TAIL"])
    assert redactor.redact("prefix-shared-PRIVATE_TAIL") == "[REDACTED]"


def test_known_value_containing_a_redaction_marker_is_still_hidden():
    value = "prefix-[REDACTED]-private"
    assert Redactor([value]).redact(value) == "[REDACTED]"


def test_partial_marker_overlap_does_not_corrupt_replacement_markers():
    redactor = Redactor(["R", "TED]-private"])
    once = redactor.redact("[REDACTED]-private")
    assert once == "[REDACTED]"
    assert redactor.redact(once) == once


def test_repeated_redaction_preserves_adjacent_assertion_details():
    redactor = Redactor()
    once = redactor.redact('{"token":"private"}ACTUAL=one EXPECTED=two')
    assert "private" not in once
    assert redactor.redact(once) == once
    assert "ACTUAL=one EXPECTED=two" in once


def test_native_surrogate_strings_become_publishable_unicode():
    report = InsoRunReport(
        plan_end=1,
        results=[
            InsoResult(
                id=1,
                status=InsoStatus.FAIL,
                description="invalid \ud800",
                message="reason \udfff",
            )
        ],
    )
    sanitized = Redactor().redact_report(report)
    assert sanitized.results[0].description == "invalid \ufffd"
    assert sanitized.results[0].message == "reason \ufffd"
    assert (
        json.loads(sanitized.model_dump_json())["results"][0]["description"]
        == "invalid \ufffd"
    )


def test_proxy_credentials_extracts_decoded_userinfo_and_ignores_invalid_urls():
    assert proxy_credentials(
        [
            "http://alice:sec@omega@proxy.example.test:8080",
            "http://proxy%20user:sec%3Aret@proxy.example.test:8080",
            "http://u:p\n::error::boom@proxy.example.test:8080",
            "http://onlyuser@proxy.example.test:8080",
            "http://:only%3Apass@proxy.example.test:8080",
            "//reluser:rel%3Apass@proxy.example.test:8080",
            "//u2:p2\r\n::error::boom@proxy.example.test:8080",
            " http://u3:p3\r\n@proxy.example.test:8080",
            "\x01http://c0user:c0pass@proxy.example.test:8080",
            "ht\ttp://ctluser:ctl\npass@proxy.example.test:8080",
            "\u00a0http://nbspuser:nbsppass@proxy.example.test:8080",
            "\x01\u00a0http://mixuser:mixpass@proxy.example.test:8080",
            "\u00a0http://nbspctl:p\r\nctl@proxy.example.test:8080",
            "http://proxy.example.test?email=a@b.com",
            "http://proxy.example.test#a@b",
            "http://proxy.example.test/a@b",
            "https://no-auth.example.test:8443",
            "not-a-url",
            None,
            "",
            "http://[invalid-ipv6",
        ]
    ) == [
        "alice",
        "sec@omega",
        "proxy%20user",
        "proxy user",
        "sec%3Aret",
        "sec:ret",
        "u",
        "p\n::error::boom",
        "p::error::boom",
        "onlyuser",
        "only%3Apass",
        "only:pass",
        "reluser",
        "rel%3Apass",
        "rel:pass",
        "u2",
        "p2\r\n::error::boom",
        "p2::error::boom",
        "u3",
        "p3\r\n",
        "p3",
        "c0user",
        "c0pass",
        "ctluser",
        "ctl\npass",
        "ctlpass",
        "nbspuser",
        "nbsppass",
        "mixuser",
        "mixpass",
        "nbspctl",
        "p\r\nctl",
        "pctl",
    ]


def test_proxy_credentials_redacts_and_masks_password_with_at_sign():
    secrets = proxy_credentials(["http://alice:sec@omega@proxy.example.test:8080"])
    assert Redactor(values=secrets).redact("leaked sec@omega") == "leaked [REDACTED]"
    assert "::add-mask::sec@omega" in mask_commands(secrets)


def test_proxy_credentials_redacts_and_masks_nbsp_prefixed_proxy():
    secrets = proxy_credentials(
        ["\u00a0http://nbspuser:nbsppass@proxy.example.test:8080"]
    )
    assert Redactor(values=secrets).redact("leaked nbsppass") == "leaked [REDACTED]"
    assert "::add-mask::nbsppass" in mask_commands(secrets)


_C0_AND_SPACE = st.text(
    alphabet="".join(chr(code) for code in range(0x21)) + "\u00a0\u2003\u3000",
    max_size=3,
)
_URL_SCHEME_CHARS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-\t\r\n",
    max_size=12,
)
_USERINFO_PART = st.text(
    alphabet="abcXYZ0123456789@:%.-_+\t\r\n\x01 ",
    min_size=1,
    max_size=16,
)
_PROXY_FUZZ = st.text(
    alphabet="abc12:/?#@%[]\t\r\n\x00\x01. ",
    max_size=40,
)


def _assert_masked_and_present(found: set[str], raw: str) -> None:
    assert raw in found
    decoded = unquote(raw)
    if decoded:
        assert decoded in found


def _assert_safe_mask_commands(found: set[str]) -> None:
    for command in mask_commands(found):
        assert command.startswith("::add-mask::")
        assert "\r" not in command
        assert "\n" not in command


@given(url=_PROXY_FUZZ)
@settings(max_examples=300, deadline=None)
def test_proxy_credentials_never_misses_urlsplit_userinfo(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return
    found = set(proxy_credentials([url]))
    for part in (parsed.username, parsed.password):
        if part:
            _assert_masked_and_present(found, part)
    _assert_safe_mask_commands(found)


@given(
    leading=_C0_AND_SPACE,
    scheme_tail=_URL_SCHEME_CHARS,
    use_scheme=st.booleans(),
    user=_USERINFO_PART,
    password=_USERINFO_PART,
    host_suffix=st.sampled_from(
        [
            "proxy.example.test:8080",
            "proxy.example.test:8080/path?email=a@b.com#frag@x",
            "[::1]:8080",
        ]
    ),
)
@settings(max_examples=300, deadline=None)
def test_proxy_credentials_preserves_raw_authority_userinfo(
    leading, scheme_tail, use_scheme, user, password, host_suffix
):
    prefix = f"h{scheme_tail}:" if use_scheme else ""
    url = f"{leading}{prefix}//{user}:{password}@{host_suffix}"
    found = set(proxy_credentials([url]))
    user_key, _, rest = f"{user}:{password}".partition(":")
    for raw in (user_key, rest):
        if raw:
            _assert_masked_and_present(found, raw)
    _assert_safe_mask_commands(found)


@given(
    suffix=st.sampled_from(
        [
            "/a@b:c",
            "?email=user:pass@example.test",
            "#token=user:pass@example.test",
            "//user:pass@example.test",
        ]
    )
)
@settings(max_examples=20, deadline=None)
def test_proxy_credentials_ignores_at_outside_authority(suffix):
    assert proxy_credentials([f"http://proxy.example.test:8080{suffix}"]) == []


def test_redact_report_in_place_vs_copy_and_unicode_prefilter():
    report = InsoRunReport(
        plan_end=1,
        results=[
            InsoResult(
                id=1,
                status=InsoStatus.PASS,
                description="check",
                message="x-amz-credential=AKIA123456 \u017fecret=unicodeval api_\u212aey=kelvin",
            )
        ],
    )
    copied = Redactor(["AKIA123456"]).redact_report(report)
    assert "AKIA123456" in (report.results[0].message or "")
    assert "AKIA123456" not in (copied.results[0].message or "")
    assert "unicodeval" not in (copied.results[0].message or "")
    assert "kelvin" not in (copied.results[0].message or "")

    mutated = Redactor(["AKIA123456"]).redact_report(report, in_place=True)
    assert mutated is report
    assert "AKIA123456" not in (report.results[0].message or "")
    assert "unicodeval" not in (report.results[0].message or "")
    assert "kelvin" not in (report.results[0].message or "")


def test_redact_known_overlap_with_existing_marker_and_surrogates():
    redactor = Redactor(["abcd", "bcde"])
    assert redactor.redact("xxabcde\ud800yy") == "xx[REDACTED]\ufffdyy"
    assert redactor.redact("xx[REDACTED]e") == "xx[REDACTED]e"
    assert redactor.redact("[REDACTED]bcde") == "[REDACTED][REDACTED]"
    assert Redactor(["D]b"]).redact("[REDACTED]bcde") == "[REDACTED]cde"
    assert redactor.redact("plain text with no secrets") == "plain text with no secrets"


def test_stubbed_completed_report_is_not_mutated_in_place(monkeypatch):
    import subprocess
    from insomnia_run import engine, runner

    caller_report = InsoRunReport(
        plan_end=1,
        results=[
            InsoResult(
                id=1,
                status=InsoStatus.PASS,
                description="check",
                message="Authorization: Bearer supersecretvalue",
            )
        ],
    )
    cp = subprocess.CompletedProcess(
        args=["inso"],
        returncode=0,
        stdout="TAP version 13\n1..1\nok 1 - a\n",
        stderr="",
    )
    monkeypatch.setattr(runner.InsoRunner, "_supports_native_report", lambda _: False)
    monkeypatch.setattr(runner.InsoRunner, "_run_command", lambda *_: cp)
    monkeypatch.setattr(
        runner.InsoRunner, "_completed_report", lambda *_: caller_report
    )
    monkeypatch.setattr(engine, "_echo", lambda *_, **__: None)
    engine.execute_run(
        InsoCollectionOptions(working_dir=".", identifier="wrk_1"),
        engine.ReportOptions(redact_value=["supersecretvalue"]),
        emit_markdown=False,
    )
    assert caller_report.results[0].message == "Authorization: Bearer supersecretvalue"


def test_native_report_ownership_distinguishes_default_and_patched_methods(
    tmp_path, monkeypatch
):
    import subprocess
    from insomnia_run import runner
    from insomnia_run.models import RunType

    native_path = tmp_path / "report.json"
    native_path.write_text("{}", encoding="utf-8")
    options = InsoCollectionOptions(working_dir=str(tmp_path), identifier="wrk_1")
    cp = subprocess.CompletedProcess(args=["inso"], returncode=0, stdout="", stderr="")
    default_report = InsoRunReport(plan_end=1)
    monkeypatch.setattr(runner, "parse_native_report", lambda *_, **__: default_report)

    instance = runner.InsoRunner()
    completed = instance._completed_report(cp, options, RunType.COLLECTION, native_path)
    assert completed is default_report
    assert instance.consume_fresh_report(completed) is True

    timeout_err = subprocess.TimeoutExpired(
        cmd=["inso"], timeout=1, output="", stderr=""
    )
    timed_out = instance._timeout_report(timeout_err, options, native_path)
    assert timed_out is default_report
    assert instance.consume_fresh_report(timed_out) is True

    caller_report = InsoRunReport(plan_end=1)
    instance._native_report = lambda *_, **__: caller_report
    patched_inst = instance._completed_report(
        cp, options, RunType.COLLECTION, native_path
    )
    assert instance.consume_fresh_report(patched_inst) is False
    patched_inst_to = instance._timeout_report(timeout_err, options, native_path)
    assert instance.consume_fresh_report(patched_inst_to) is False

    del instance._native_report
    monkeypatch.setattr(
        runner.InsoRunner,
        "_native_report",
        staticmethod(lambda *_, **__: caller_report),
    )
    patched_cls = instance._completed_report(
        cp, options, RunType.COLLECTION, native_path
    )
    assert instance.consume_fresh_report(patched_cls) is False
    patched_cls_to = instance._timeout_report(timeout_err, options, native_path)
    assert instance.consume_fresh_report(patched_cls_to) is False


def test_engine_redact_report_handles_patched_class_wrapper(monkeypatch):
    from insomnia_run import engine

    called: list[bool] = []
    report = InsoRunReport(plan_end=1)

    def wrapper(self, target):
        called.append(True)
        return target

    monkeypatch.setattr(Redactor, "redact_report", wrapper)
    result = engine._redact_report(report, Redactor(), in_place=True)
    assert called == [True]
    assert result is report


_ALL_CREDENTIAL_NAMES = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api_key",
    "api-key",
    "apikey",
    "access_key",
    "access-key",
    "accesskey",
    "access_token",
    "access-token",
    "accesstoken",
    "refresh_token",
    "refresh-token",
    "refreshtoken",
    "client_secret",
    "client-secret",
    "clientsecret",
    "password",
    "passwd",
    "secret",
    "token",
    "x-amz-signature",
    "x-amz-credential",
    "signature",
    "sig",
)
_ALL_HEADER_NAMES = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
)


@pytest.mark.parametrize("name", _ALL_CREDENTIAL_NAMES)
@pytest.mark.parametrize("case", ("lower", "upper"))
def test_ascii_prefilter_redacts_all_credential_names(name, case):
    rendered_name = name.upper() if case == "upper" else name
    redacted = Redactor().redact(f"{rendered_name}=privateval")
    assert "privateval" not in redacted
    assert "[REDACTED]" in redacted


@pytest.mark.parametrize("header", _ALL_HEADER_NAMES)
@pytest.mark.parametrize("case", ("lower", "upper"))
def test_ascii_prefilter_redacts_all_header_names(header, case):
    rendered_header = header.upper() if case == "upper" else header
    redacted = Redactor().redact(f"{rendered_header}: alpha123 beta456")
    assert "alpha123" not in redacted
    assert "beta456" not in redacted
    assert "[REDACTED]" in redacted


def test_url_env_var_does_not_over_redact_short_query_values():
    redactor = Redactor(env_vars=["CALLBACK_URL=https://example.com/cb?a=1&sig=e"])
    assert redactor.redact("Tests passed") == "Tests passed"
    assert "::add-mask::e" not in mask_commands(redactor.values)
    assert "https://example.com/cb?a=1&sig=e" not in redactor.redact(
        "url=https://example.com/cb?a=1&sig=e"
    )
    assert "sig=[REDACTED]" in Redactor().redact("GET https://example.com/cb?a=1&sig=e")
    first_param = Redactor(env_vars=["API_URL=https://x.com?token=FIRST_SECRET&a=1"])
    assert first_param.redact("FIRST_SECRET") == "[REDACTED]"
    dict_param = Redactor(env_vars={"API_URL": "https://x.com?token=DICT_SECRET&a=1"})
    assert dict_param.redact("DICT_SECRET") == "[REDACTED]"


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        (
            r"{\"authorization\": \"Bearer supersecret123\","
            r" \"password\": \"hunter2\"}",
            ("supersecret123", "hunter2"),
        ),
        (
            json.dumps(json.dumps({"token": "abc\\", "x": "PUBLIC"})),
            ("abc\\\\",),
        ),
        (
            'token=Bearer "quotedVal123"\nauthorization=Bearer\xa0nbspVal456',
            ("quotedVal123", "nbspVal456"),
        ),
        (
            "prefix_https://user:prefixedPass123@api.example.com/v1",
            ("user", "prefixedPass123"),
        ),
        (
            r"{\"token\":\"sample-jwt-val\",\"api_key\":\"sample-api-val\"}",
            ("sample-jwt-val", "sample-api-val"),
        ),
        (
            "https://alice@corp.com:MySecretPass123@api.example.com/v1",
            ("alice", "corp.com", "MySecretPass123"),
        ),
        (
            "https://user:" + "a" * 1200 + "@api.example.com/v1",
            ("user", "a" * 100),
        ),
        (
            "X-Auth-Token: Bearer supersecret123\nApi-Key: CustomScheme supersecret456",
            ("supersecret123", "supersecret456"),
        ),
        (
            "prefix X-Auth-Token: Bearer inlineSecret789",
            ("inlineSecret789",),
        ),
        (
            "https://example.com/cb?auth%5Ftoken=supersecret123&my%5Fsecret=topsecret456",
            ("supersecret123", "topsecret456"),
        ),
    ],
)
def test_pattern_redaction_closes_bypass_vectors(text, hidden):
    redacted = Redactor().redact(text)
    for secret in hidden:
        assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_unpadded_base64url_secrets_match_bidirectionally():
    plain = "mysecret12"
    unpadded = (
        base64.urlsafe_b64encode(plain.encode("utf-8")).decode("ascii").rstrip("=")
    )
    assert Redactor(values=[plain]).redact(f"val {unpadded}") == "val [REDACTED]"
    assert Redactor(values=[unpadded]).redact(f"val {plain}") == "val [REDACTED]"
    assert Redactor(values=["c2VjcmV0===="]).redact("secret") == "secret"


def test_lone_surrogates_in_secrets_and_masks_do_not_crash():
    redactor = Redactor(values=["abc\udc80def"])
    assert redactor.redact("abc\udc80def") == "[REDACTED]"
    commands = mask_commands(["abc\udc80def", "abc\ud801def"])
    assert commands == ["::add-mask::abc\ufffddef"]


def test_engine_pre_truncates_large_raw_output_and_redacts_tail_secret():
    from insomnia_run import engine

    tail_marker = "TAIL_MARKER_VALUE_9876"
    boundary_value = "boundary_marker_value"
    raw = (
        "A" * (1024 * 1024)
        + boundary_value
        + "Z" * (64 * 1024)
        + "Authorization: Bearer "
        + "B" * 70_000
        + tail_marker
    )
    report = InsoRunReport(plan_end=1, raw_output=raw)
    redacted = engine._redact_report(
        report, Redactor(values=[tail_marker, boundary_value]), in_place=False
    )
    assert tail_marker not in (redacted.raw_output or "")
    assert "boundary_marker_value" not in (redacted.raw_output or "")
    assert "[REDACTED]" in (redacted.raw_output or "")
    assert len((redacted.raw_output or "").encode("utf-8")) <= 1024 * 1024
    assert report.raw_output == raw


def test_auth_scheme_quoted_values_stay_bounded():
    redactor = Redactor()
    escaped = r"authorization=Bearer \"secret\", \"msg\":\"hello world\""
    out = redactor.redact(escaped)
    assert "secret" not in out
    assert "hello world" in out
    unclosed = 'authorization=Bearer "unclosed secret&public=ok'
    assert "unclosed secret" not in redactor.redact(unclosed)


def test_noop_redactor_does_not_mutate_report_when_truncating():
    from insomnia_run import engine

    class _NoOp:
        def redact_report(self, target, *, in_place=False):
            del in_place
            return target

    raw = "abc\ud800def"
    report = InsoRunReport(plan_end=0, raw_output=raw)
    out = engine._redact_report(report, _NoOp(), in_place=False)
    assert out is not report
    assert out.raw_output == "abc\ufffddef"
    assert report.raw_output == raw


def test_malformed_url_env_var_does_not_raise_and_still_redacts_query():
    first_url = "http://alice:pwval@exam\uff0fple.test/?token=tokval123"
    second_url = "http://alice:pwval@[invalid/?token=tokval456"
    redactor = Redactor(
        env_vars=[
            f"CALLBACK_URL={first_url}",
            f"ALT_URL={second_url}",
        ]
    )
    assert "tokval123" not in redactor.redact("tokval123")
    assert "tokval456" not in redactor.redact("tokval456")
    assert first_url not in redactor.redact(first_url)
    assert second_url not in redactor.redact(second_url)
    commands = mask_commands(redactor.values)
    assert "::add-mask::tokval123" in commands
    assert "::add-mask::tokval456" in commands


def test_overlapping_secret_chain_scales_linearly():
    import time

    redactor = Redactor(["abc", "bcde", "efab"])
    text = "abcdef" * 2400
    started = time.monotonic()
    out = redactor.redact(text)
    elapsed = time.monotonic() - started
    assert out == "[REDACTED]f"
    assert elapsed < 1.0

    long_env = Redactor(["abc", "bcde"], env_vars={"PAYLOAD": "x" * 12000})
    started_long = time.monotonic()
    out_long = long_env.redact("abcde" * 2400)
    elapsed_long = time.monotonic() - started_long
    assert out_long == "[REDACTED]"
    assert elapsed_long < 1.0


def test_escaped_single_quoted_assignment_redacts_full_value():
    redactor = Redactor()
    assert redactor.redact(r"password=\'two words\'") == r"password=\'[REDACTED]\'"
    assert (
        redactor.redact(r"{\'password\':\'two words\'}")
        == r"{\'password\':\'[REDACTED]\'}"
    )
    assert (
        redactor.redact(r"authorization=Bearer \'two words\' public=ok")
        == r"authorization=[REDACTED] public=ok"
    )
