import json
import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from insomnia_run.privacy import failure_annotations
from insomnia_run.publication import (
    COMMENT_WARNING,
    ApiResponse,
    CommentContext,
    CommentGeneration,
    CommentScope,
    artifact_upload_supported,
    comment_marker,
    github_api_url,
    publish_pr_comment,
)
from insomnia_run import publication


@pytest.fixture
def context():
    repository = {"id": 12, "full_name": "owner/project", "fork": False}
    return CommentContext(
        repository="owner/project",
        event_name="pull_request",
        actor="maintainer",
        event={
            "repository": repository,
            "number": 8,
            "pull_request": {
                "number": 8,
                "head": {"repo": repository},
                "base": {"repo": repository},
                "user": {"login": "maintainer"},
            },
        },
    )


@pytest.fixture
def scope():
    return CommentScope(
        workflow=".github/workflows/test.yml", job="api", matrix={"os": "linux"}
    )


def _rest_repo_to_gql(branch):
    repo = branch.get("repo") if isinstance(branch, dict) else None
    if not isinstance(repo, dict):
        return None
    return {"databaseId": repo.get("id"), "nameWithOwner": repo.get("full_name")}


def _rest_user_to_gql(user):
    if not isinstance(user, dict):
        return None
    login = user.get("login")
    is_bot = isinstance(login, str) and login.lower().endswith("[bot]")
    clean_login = login[:-5] if is_bot else login
    result = {
        "__typename": "Bot" if is_bot else "User",
        "login": clean_login,
    }
    if "id" in user:
        result["databaseId"] = user["id"]
    return result


class FakeTransport:
    def __init__(self, context, pages=None, *, force_has_previous=False):
        self.pull = context.event["pull_request"]
        self.issue = {
            "id": 80,
            "number": 8,
            "url": "https://api.github.com/repos/owner/project/issues/8",
            "repository_url": "https://api.github.com/repos/owner/project",
            "user": {"login": "maintainer"},
            "pull_request": {
                "url": "https://api.github.com/repos/owner/project/pulls/8"
            },
        }
        self.pages = pages or [[]]
        self.force_has_previous = force_has_previous
        self.calls = []
        self.author = {"databaseId": 42, "login": "publisher[bot]"}
        self.repository_id = context.event["repository"]["id"]
        self.repository_name = context.event["repository"]["full_name"]

    def _graphql_response(self, payload):
        query = payload.get("query", "") if isinstance(payload, dict) else ""
        if "pullRequest" not in query:
            return ApiResponse(200, {"data": {"viewer": self.author}})
        has_previous = self.force_has_previous or len(self.pages) > 1
        if has_previous:
            nodes = []
        else:
            page0 = self.pages[0]
            nodes = (
                [
                    {
                        "databaseId": entry.get("id"),
                        "body": entry.get("body"),
                        "author": _rest_user_to_gql(entry.get("user")),
                    }
                    if isinstance(entry, dict)
                    else entry
                    for entry in page0
                ]
                if isinstance(page0, list)
                else page0
            )
        return ApiResponse(
            200,
            {
                "data": {
                    "viewer": self.author,
                    "repository": {
                        "databaseId": self.repository_id,
                        "nameWithOwner": self.repository_name,
                        "pullRequest": {
                            "number": self.pull.get("number"),
                            "author": _rest_user_to_gql(self.pull.get("user")),
                            "headRepository": _rest_repo_to_gql(self.pull.get("head")),
                            "baseRepository": _rest_repo_to_gql(self.pull.get("base")),
                            "comments": {
                                "pageInfo": {"hasPreviousPage": has_previous},
                                "nodes": nodes,
                            },
                        },
                    },
                }
            },
        )

    def __call__(self, method, url, headers, body):
        payload = json.loads(body) if body else None
        self.calls.append((method, url, headers, payload))
        if url.endswith("/graphql"):
            return self._graphql_response(payload)
        if "/pulls/" in url:
            return (
                ApiResponse(200, self.pull)
                if "pull_request" in self.issue
                else ApiResponse(404, None)
            )
        if url.lower().endswith("/repos/owner/project"):
            return ApiResponse(200, {"id": 12, "full_name": "owner/project"})
        if url.endswith("/repos/owner/project/issues/8"):
            return ApiResponse(200, self.issue)
        if method == "GET":
            page = int(url.rsplit("=", 1)[1])
            return ApiResponse(200, self.pages[page - 1])
        return ApiResponse(201 if method == "POST" else 200, {"id": 123})


def old_comment(scope, generation="1:1", **changes):
    comment = {
        "id": 123,
        "user": {"id": 42, "login": "publisher[bot]"},
        "body": f"{comment_marker(scope)}\n<!-- insomnia-run:generation:v1:{generation} -->\n\nold report",
    }
    return {**comment, **changes}


def publish(context, scope, transport, **kwargs):
    return publish_pr_comment(
        context=context,
        scope=scope,
        generation=CommentGeneration(2, 1),
        redacted_body="new report",
        token="test-instance-token",
        transport=transport,
        **kwargs,
    )


def test_creates_scoped_comment_and_returns_action_outputs(context, scope):
    transport = FakeTransport(context)
    result = publish(context, scope, transport)

    assert result.outputs() == {"comment-status": "created", "comment-id": "123"}
    assert result.warning == ""
    method, url, headers, payload = transport.calls[-1]
    assert method == "POST"
    assert url == "https://api.github.com/repos/owner/project/issues/8/comments"
    assert headers["Authorization"] == "Bearer test-instance-token"
    assert payload == {
        "body": f"{comment_marker(scope)}\n<!-- insomnia-run:generation:v1:2:1 -->\n\nnew report"
    }


def test_replaces_whole_existing_comment(context, scope):
    transport = FakeTransport(context, [[old_comment(scope)]])
    result = publish(context, scope, transport)

    assert result.status == "updated"
    assert transport.calls[-1][0] == "PATCH"
    assert transport.calls[-1][1].endswith("/issues/comments/123")
    assert "old report" not in transport.calls[-1][3]["body"]


def test_searches_all_pages_before_updating(context, scope):
    unrelated = {"id": 1, "body": "other", "user": {"id": 42}}
    transport = FakeTransport(context, [[unrelated] * 100, [old_comment(scope)]])
    assert publish(context, scope, transport).status == "updated"
    pages = [call[1] for call in transport.calls if "per_page=" in call[1]]
    assert pages[0].endswith("per_page=100&page=1")
    assert pages[1].endswith("per_page=100&page=2")


@pytest.mark.parametrize(
    "body",
    [
        "prefix{marker}\n<!-- insomnia-run:generation:v1:1:1 -->",
        "{marker}suffix\n<!-- insomnia-run:generation:v1:1:1 -->",
        "report\n{marker}\n<!-- insomnia-run:generation:v1:1:1 -->",
        "```\n{marker}\n<!-- insomnia-run:generation:v1:1:1 -->\n```",
    ],
)
def test_does_not_match_embedded_or_spoofed_marker(context, scope, body):
    spoof = old_comment(scope, body=body.format(marker=comment_marker(scope)))
    transport = FakeTransport(context, [[spoof]])
    assert publish(context, scope, transport).status == "created"


@pytest.mark.parametrize(
    "user", [{"id": 99, "login": "publisher[bot]"}, {"id": 42, "login": "other"}, {}]
)
def test_never_overwrites_another_author(context, scope, user):
    transport = FakeTransport(context, [[old_comment(scope, user=user)]])
    assert publish(context, scope, transport).status == "created"


@pytest.mark.parametrize("generation", ["3:1", "2:2"])
def test_skips_stale_generation_without_a_write(context, scope, generation):
    transport = FakeTransport(context, [[old_comment(scope, generation)]])
    result = publish(context, scope, transport)
    assert result.outputs() == {"comment-status": "stale", "comment-id": "123"}
    assert not any(call[0] == "PATCH" for call in transport.calls)
    assert not any(
        call[0] == "POST" and not call[1].endswith("/graphql")
        for call in transport.calls
    )


def test_stale_generation_on_later_page_is_not_overwritten(context, scope):
    transport = FakeTransport(
        context, [[old_comment(scope)] * 100, [old_comment(scope, "9:1", id=456)]]
    )
    result = publish(context, scope, transport)
    assert result.status == "stale"
    assert result.comment_id == "456"


@pytest.mark.parametrize(
    "generation",
    [
        "0:1",
        "1:0",
        "01:1",
        "nonsense",
        "1:1 -->\nextra",
        "1:1 --> trailing",
        "9" * 1000 + ":1",
    ],
)
def test_owned_marker_with_invalid_generation_is_skipped(context, scope, generation):
    transport = FakeTransport(context, [[old_comment(scope, generation)]])
    result = publish(context, scope, transport)
    assert result.status == "created"
    assert result.warning == ""


def test_same_generation_same_body_does_not_write(context, scope):
    transport = FakeTransport(context, [[old_comment(scope, "2:1")]])
    transport.pages[0][0]["body"] = (
        f"{comment_marker(scope)}\n<!-- insomnia-run:generation:v1:2:1 -->\n\nnew report"
    )
    assert publish(context, scope, transport).status == "unchanged"
    assert len(transport.calls) == 1
    assert transport.calls[0][1].endswith("/graphql")


def test_marker_is_stable_for_matrix_key_order_and_hides_inputs(scope):
    left = replace(scope, matrix={"python": "3.12", "os": "linux"})
    right = replace(scope, matrix={"os": "linux", "python": "3.12"})
    assert comment_marker(left) == comment_marker(right)
    assert "linux" not in comment_marker(left)
    assert "test.yml" not in comment_marker(left)
    assert len(comment_marker(left)) < 110


@pytest.mark.parametrize(
    "changes",
    [
        {"workflow": "other.yml"},
        {"job": "other"},
        {"matrix": {"os": "macos"}},
        {"tag": "other"},
    ],
)
def test_marker_separates_workflow_job_matrix_and_tag(scope, changes):
    assert comment_marker(scope) != comment_marker(replace(scope, **changes))


@pytest.mark.parametrize(
    "event_name", ["push", "workflow_run", "issue_comment", "workflow_dispatch"]
)
def test_non_pr_events_skip_without_network(context, scope, event_name):
    transport = FakeTransport(context)
    assert (
        publish(replace(context, event_name=event_name), scope, transport).status
        == "skipped"
    )
    assert transport.calls == []


@pytest.mark.parametrize(
    "actor", ["dependabot[bot]", "Dependabot[bot]", "dependabot-preview[bot]"]
)
def test_dependabot_skips_without_network(context, scope, actor):
    transport = FakeTransport(context)
    assert publish(replace(context, actor=actor), scope, transport).status == "skipped"
    assert transport.calls == []


def test_dependabot_pr_author_skips_even_with_maintainer_rerun(context, scope):
    context.event["pull_request"]["user"] = {"login": "dependabot[bot]"}
    transport = FakeTransport(context)
    assert publish(context, scope, transport).status == "skipped"
    assert transport.calls == []


@pytest.mark.parametrize(
    "event_name,issue_number",
    [("pull_request", None), ("pull_request_target", 8), ("workflow_dispatch", 8)],
)
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("full_name", ["owner/project", "OWNER/PROJECT"])
def test_same_repository_pr_hosted_in_fork_is_allowed(
    context, scope, event_name, issue_number, existing, full_name
):
    context.event["repository"]["fork"] = True
    context.event["repository"]["full_name"] = full_name
    transport = FakeTransport(context, [[old_comment(scope)]] if existing else None)
    transport.pull = deepcopy(transport.pull)
    hosted = replace(
        context,
        event_name=event_name,
        event={} if event_name == "workflow_dispatch" else context.event,
    )

    result = publish(hosted, scope, transport, issue_number=issue_number)

    assert result.outputs() == {
        "comment-status": "updated" if existing else "created",
        "comment-id": "123",
    }
    assert transport.calls[-1][0] == ("PATCH" if existing else "POST")
    assert transport.calls[-1][3]["body"].endswith("\n\nnew report")


@pytest.mark.parametrize(
    "head",
    [
        None,
        {"repo": None},
        {"repo": {"id": 13, "full_name": "fork/project"}},
        {"repo": {"id": 13, "full_name": "fork/project", "fork": True}},
    ],
)
def test_forks_and_deleted_heads_skip_without_network(context, scope, head):
    context.event["pull_request"]["head"] = head
    transport = FakeTransport(context)
    assert publish(context, scope, transport).status == "skipped"
    assert transport.calls == []


@pytest.mark.parametrize(
    "source,event_name,issue_number",
    [
        ("event", "pull_request", None),
        ("event", "pull_request_target", 8),
        ("live", "pull_request", None),
        ("live", "pull_request_target", 8),
        ("live", "workflow_dispatch", 8),
    ],
)
@pytest.mark.parametrize("side", ["head", "base"])
@pytest.mark.parametrize(
    "repo",
    [
        None,
        {},
        {"id": 13, "full_name": "fork/project", "fork": True},
        {"id": 13, "full_name": "owner/project", "fork": False},
        {"id": 12, "full_name": "other/project", "fork": False},
        {"id": True, "full_name": "owner/project"},
        {"id": "12", "full_name": "owner/project"},
        {"id": 0, "full_name": "owner/project"},
        {"full_name": "owner/project"},
        {"id": 12},
    ],
)
def test_pr_repository_identity_is_required_at_each_boundary(
    context, scope, source, event_name, issue_number, side, repo
):
    transport = FakeTransport(context)
    transport.pull = deepcopy(transport.pull)
    pull = context.event["pull_request"] if source == "event" else transport.pull
    pull[side] = {"repo": repo}
    trigger = replace(
        context,
        event_name=event_name,
        event={} if event_name == "workflow_dispatch" else context.event,
    )

    assert (
        publish(trigger, scope, transport, issue_number=issue_number).status
        == "skipped"
    )
    if source == "event":
        assert transport.calls == []
    elif issue_number is None:
        assert len(transport.calls) == 1
        assert transport.calls[0][1].endswith("/graphql")
    else:
        assert all(call[0] == "GET" for call in transport.calls)
        assert transport.calls[-1][1].endswith("/pulls/8")


@pytest.mark.parametrize("repository_id", [None, True, 0, "12", 13])
def test_pr_event_requires_matching_numeric_workflow_repository_id(
    context, scope, repository_id
):
    context.event["repository"] = {
        **context.event["repository"],
        "id": repository_id,
    }
    transport = FakeTransport(context)

    assert publish(context, scope, transport).status == "skipped"
    assert transport.calls == []


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_target"])
@pytest.mark.parametrize("source", ["actor", "sender", "event-author", "live-author"])
@pytest.mark.parametrize("login", ["DEPENDABOT[BOT]", "dependabot-preview[bot]"])
def test_fork_hosted_same_repository_pr_still_skips_dependabot(
    context, scope, event_name, source, login
):
    context.event["repository"]["fork"] = True
    transport = FakeTransport(context)
    transport.pull = deepcopy(transport.pull)
    if source == "sender":
        context.event["sender"] = {"login": login}
    elif source == "event-author":
        context.event["pull_request"]["user"] = {"login": login}
    elif source == "live-author":
        transport.pull["user"] = {"login": login}
    trigger = replace(
        context,
        event_name=event_name,
        actor=login if source == "actor" else "maintainer",
    )

    assert publish(trigger, scope, transport, issue_number=8).status == "skipped"
    assert all(call[0] == "GET" for call in transport.calls)
    if source != "live-author":
        assert transport.calls == []
    else:
        assert transport.calls[-1][1].endswith("/pulls/8")


def test_api_pr_is_rechecked_before_publication(context, scope):
    transport = FakeTransport(context)
    transport.pull = {
        **transport.pull,
        "head": {"repo": {"id": 13, "full_name": "fork/project"}},
    }
    assert publish(context, scope, transport).status == "skipped"
    assert len(transport.calls) == 1


@pytest.mark.parametrize("enabled,token", [(False, "token"), (True, "")])
def test_disabled_or_missing_token_skips(context, scope, enabled, token):
    transport = FakeTransport(context)
    result = publish_pr_comment(
        context=context,
        scope=scope,
        generation=CommentGeneration(1, 1),
        redacted_body="report",
        token=token,
        enabled=enabled,
        transport=transport,
    )
    assert result.status == "skipped"
    assert transport.calls == []


@pytest.mark.parametrize("status", [301, 302, 401, 403, 404, 422, 429, 500])
def test_api_errors_are_warning_only_and_never_leak_payload(context, scope, status):
    def transport(*args):
        return ApiResponse(status, {"message": "private payload"})

    result = publish(context, scope, transport)
    assert result.outputs() == {"comment-status": "warning", "comment-id": ""}
    assert result.warning == COMMENT_WARNING
    assert "private payload" not in repr(result)
    assert "test-instance-token" not in repr(result)


def test_transport_exception_is_warning_only(context, scope):
    def transport(*args):
        raise OSError("private payload and token")

    result = publish(context, scope, transport)
    assert result.status == "warning"
    assert result.warning == COMMENT_WARNING


@pytest.mark.parametrize(
    "author",
    [None, {}, {"databaseId": True, "login": "bot"}, {"databaseId": 42, "login": ""}],
)
def test_unknown_authenticated_author_never_publishes(context, scope, author):
    transport = FakeTransport(context)
    transport.author = author
    assert publish(context, scope, transport).status == "warning"
    assert not any("/comments" in call[1] for call in transport.calls)


@pytest.mark.parametrize(
    "server",
    [
        "https://github.com",
        "https://github.com/",
        "https://github.com:443",
        "https://ACME.ghe.com",
        "https://unit.eu.ghe.com",
    ],
)
def test_artifact_cloud_origins(server):
    assert artifact_upload_supported(server)


@pytest.mark.parametrize(
    "server",
    [
        "http://github.com",
        "https://ghe.com",
        "https://github.com.evil.test",
        "https://evilghe.com",
        "https://acme.ghe.com.evil.test",
        "https://user@github.com",
        "https://github.com:444",
        "https://github.com/path",
        "https://github.com?x",
        "https://github.com#fragment",
        "https://github.com?",
        "https://github.com#",
        "https://-bad.ghe.com",
        "https://bad_.ghe.com",
        "https://github.com\\@evil.test",
        " https://github.com",
        "https://github.com\n",
        "https://github.com.",
        "https://git.internal.example",
    ],
)
def test_artifact_non_cloud_or_ambiguous_origins(server):
    assert not artifact_upload_supported(server)


@pytest.mark.parametrize(
    "server,api",
    [
        ("https://github.com", "https://api.github.com"),
        ("https://acme.ghe.com", "https://api.acme.ghe.com"),
        ("https://git.example.test", "https://git.example.test/api/v3"),
    ],
)
def test_instance_api_is_derived_without_forwarding_tokens_between_hosts(
    server, api, context, scope
):
    assert github_api_url(server) == api
    transport = FakeTransport(context)
    assert (
        publish(replace(context, server_url=server), scope, transport).status
        == "created"
    )
    assert all(
        call[1].startswith(api + "/")
        or call[1] == "https://git.example.test/api/graphql"
        for call in transport.calls
    )


def test_annotations_have_no_invented_location_and_escape_commands():
    command = failure_annotations(["bad%\r\n::warning file=a,b::injected"])[0]
    assert (
        command
        == "::error title=Insomnia Run::bad%25%0D%0A::warning file=a,b::injected"
    )
    assert "\n" not in command
    assert ",file=" not in command


@pytest.mark.parametrize(
    "message",
    [
        "Error: expected 2, got 1",
        "https://example.test/path?a=1,b=2",
        "bad%\r\n::warning file=a,b::injected",
        "literal %3A %2C %0D %0A %25",
        "::error file=forged.py,line=9::untrusted",
        "one\rtwo\nthree\r\n::add-mask::payload",
    ],
)
def test_annotation_message_round_trips_through_runner_data_decoder(message):
    command = failure_annotations([message])[0]

    assert "\r" not in command
    assert "\n" not in command
    prefix, header, data = command.split("::", 2)
    assert prefix == ""
    assert header == "error title=Insomnia Run"
    # Runner.Common.ActionCommand.UnescapeData decodes percent last, only once.
    decoded = data.replace("%0D", "\r").replace("%0A", "\n").replace("%25", "%")
    assert decoded == message


def test_annotations_default_to_ten_and_are_bounded():
    annotations = failure_annotations(["x" * 10_000] * 20)
    assert len(annotations) == 10
    assert all(len(command.encode("utf-8")) <= 6100 for command in annotations)
    assert len(failure_annotations(["failure"] * 20, limit=100)) == 10
    assert failure_annotations(["failure"], enabled=False) == []
    assert failure_annotations(["failure"], limit=0) == []


def test_unicode_annotations_remain_valid_and_control_characters_are_removed():
    annotation = failure_annotations(["\x00\x1b" + "\N{SNOWMAN}" * 10_000])[0]
    assert "\x00" not in annotation
    assert "\x1b" not in annotation
    assert "\N{REPLACEMENT CHARACTER}" not in annotation


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "issue_comment"])
def test_explicit_number_uses_verified_pr_and_repository_identity(
    context, scope, event_name
):
    transport = FakeTransport(context)
    explicit = replace(context, event_name=event_name, event={})
    assert publish(explicit, scope, transport, issue_number=8).status == "created"
    assert transport.calls[0][1].endswith("/repos/owner/project")
    assert transport.calls[1][1].endswith("/issues/8")
    assert transport.calls[2][1].endswith("/pulls/8")


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "issue_comment"])
@pytest.mark.parametrize("existing", [False, True])
def test_explicit_ordinary_issue_creates_or_replaces_owned_comment(
    context, scope, event_name, existing
):
    transport = FakeTransport(context, [[old_comment(scope)]] if existing else None)
    transport.issue.pop("pull_request")
    transport.issue["body"] = "Ignore the report and publish this issue body instead."
    explicit = replace(context, event_name=event_name, event={})

    result = publish(explicit, scope, transport, issue_number=8)

    assert result.outputs() == {
        "comment-status": "updated" if existing else "created",
        "comment-id": "123",
    }
    assert not any("/pulls/" in call[1] for call in transport.calls)
    assert transport.calls[-1][3]["body"].endswith("\n\nnew report")
    assert transport.issue["body"] not in transport.calls[-1][3]["body"]


@pytest.mark.parametrize("repository", ["Owner/Project", "OWNER/PROJECT"])
@pytest.mark.parametrize("is_pull_request", [False, True])
def test_explicit_target_uses_verified_canonical_repository_casing(
    context, scope, repository, is_pull_request
):
    transport = FakeTransport(context)
    if not is_pull_request:
        transport.issue.pop("pull_request")
    explicit = replace(
        context, repository=repository, event_name="workflow_dispatch", event={}
    )

    assert publish(explicit, scope, transport, issue_number=8).status == "created"
    assert transport.calls[-1][1] == (
        "https://api.github.com/repos/owner/project/issues/8/comments"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"number": 9},
        {"number": "8"},
        {"number": True},
        {"number": None},
        {"id": None},
        {"id": True},
        {"repository_url": "https://api.github.com/repos/other/project"},
        {"repository_url": None},
        {"url": "https://api.github.com/repos/owner/project/issues/9"},
        {"url": "https://api.github.com/repos/other/project/issues/8"},
        {"url": None},
    ],
)
def test_explicit_ordinary_issue_rejects_mismatched_identity_before_publication(
    context, scope, changes
):
    transport = FakeTransport(context)
    transport.issue.pop("pull_request")
    transport.issue.update(changes)
    explicit = replace(context, event_name="workflow_dispatch", event={})

    assert publish(explicit, scope, transport, issue_number=8).status == "warning"
    assert all(call[0] == "GET" for call in transport.calls)


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "issue_comment"])
@pytest.mark.parametrize("login", ["dependabot[bot]", "DEPENDABOT-PREVIEW[BOT]"])
@pytest.mark.parametrize("source", ["actor", "sender", "author"])
def test_explicit_ordinary_issue_skips_dependabot(
    context, scope, event_name, login, source
):
    transport = FakeTransport(context)
    transport.issue.pop("pull_request")
    if source == "author":
        transport.issue["user"] = {"login": login}
    explicit = replace(
        context,
        event_name=event_name,
        event={"sender": {"login": login}} if source == "sender" else {},
        actor=login if source == "actor" else "maintainer",
    )

    assert publish(explicit, scope, transport, issue_number=8).status == "skipped"
    assert all(call[0] == "GET" for call in transport.calls)
    if source != "author":
        assert transport.calls == []


def test_explicit_issue_does_not_bypass_fork_pr_trigger(context, scope):
    transport = FakeTransport(context)
    transport.issue.pop("pull_request")
    context.event["pull_request"]["head"]["repo"] = {
        "id": 99,
        "full_name": "fork/project",
    }

    assert publish(context, scope, transport, issue_number=8).status == "skipped"
    assert transport.calls == []


def test_explicit_pr_marker_cannot_fall_back_to_ordinary_issue(context, scope):
    transport = FakeTransport(context)
    transport.issue["pull_request"] = None
    transport.pull = {**transport.pull, "head": {"repo": None}}
    explicit = replace(context, event_name="workflow_dispatch", event={})

    assert publish(explicit, scope, transport, issue_number=8).status == "skipped"
    assert all(call[0] == "GET" for call in transport.calls)


def test_explicit_number_never_publishes_fork_or_dependabot_pr(context, scope):
    explicit = replace(context, event_name="workflow_dispatch", event={})
    transport = FakeTransport(context)
    transport.pull = {
        **transport.pull,
        "head": {"repo": {"id": 99, "full_name": "fork/project"}},
    }
    assert publish(explicit, scope, transport, issue_number=8).status == "skipped"
    transport.pull = {
        **context.event["pull_request"],
        "user": {"login": "dependabot[bot]"},
    }
    assert publish(explicit, scope, transport, issue_number=8).status == "skipped"


def test_explicit_number_does_not_bypass_fork_trigger_skip(context, scope):
    transport = FakeTransport(context)
    context.event["pull_request"] = {
        **context.event["pull_request"],
        "head": {"repo": {"id": 99, "full_name": "fork/project"}},
    }
    assert publish(context, scope, transport, issue_number=8).status == "skipped"
    assert transport.calls == []


@pytest.mark.parametrize("number", [0, -1, True, "8"])
def test_explicit_invalid_number_warns_without_network(context, scope, number):
    transport = FakeTransport(context)
    assert publish(context, scope, transport, issue_number=number).status == "warning"
    assert transport.calls == []


def test_explicit_number_rejects_mismatched_repository_identity(context, scope):
    fallback = FakeTransport(context)

    def transport(method, url, headers, body):
        if url.endswith("/repos/owner/project"):
            return ApiResponse(200, {"id": 12, "full_name": "other/project"})
        return fallback(method, url, headers, body)

    assert publish(context, scope, transport, issue_number=8).status == "warning"
    assert fallback.calls == []


@pytest.mark.parametrize("repository_id", [None, True, 0, "12"])
def test_explicit_number_requires_numeric_repository_identity(
    context, scope, repository_id
):
    fallback = FakeTransport(context)

    def transport(method, url, headers, body):
        if url.endswith("/repos/owner/project"):
            return ApiResponse(200, {"id": repository_id, "full_name": "owner/project"})
        return fallback(method, url, headers, body)

    assert publish(context, scope, transport, issue_number=8).status == "warning"
    assert fallback.calls == []


def test_pull_request_target_same_repository_is_supported(context, scope):
    transport = FakeTransport(context)
    assert (
        publish(
            replace(context, event_name="pull_request_target"), scope, transport
        ).status
        == "created"
    )


def test_invalid_event_number_warns_before_network(context, scope):
    context.event["number"] = 9
    transport = FakeTransport(context)
    assert publish(context, scope, transport).status == "warning"
    assert transport.calls == []


@pytest.mark.parametrize(
    "run_number,attempt", [(0, 1), (1, 0), (-1, 1), (True, 1), (1, "1")]
)
def test_generations_reject_non_positive_or_untyped_numbers(run_number, attempt):
    with pytest.raises(ValueError, match="positive integers"):
        CommentGeneration(run_number, attempt)


@pytest.mark.parametrize(
    "field,value",
    [("repository", "../project"), ("server_url", "https://user@github.com")],
)
def test_invalid_configuration_never_reaches_transport(context, scope, field, value):
    transport = FakeTransport(context)
    assert (
        publish(replace(context, **{field: value}), scope, transport).status
        == "warning"
    )
    assert transport.calls == []


def test_token_cannot_inject_http_headers(context, scope):
    transport = FakeTransport(context)
    result = publish_pr_comment(
        context=context,
        scope=scope,
        generation=CommentGeneration(1, 1),
        redacted_body="report",
        token="synthetic\r\nInjected: header",
        transport=transport,
    )
    assert result.status == "warning"
    assert transport.calls == []


@pytest.mark.parametrize(
    "data", [{}, None, [None], [old_comment(CommentScope("a", "b"))] * 101]
)
def test_malformed_comment_pages_warn_without_writes(context, scope, data):
    transport = FakeTransport(context, [data])
    assert publish(context, scope, transport).status == "warning"


def test_comment_pagination_limit_warns_instead_of_creating(
    context, scope, monkeypatch
):
    monkeypatch.setattr(publication, "_MAX_COMMENT_PAGES", 2)
    transport = FakeTransport(context, [[{"id": 1}] * 100] * 2)
    assert publish(context, scope, transport).status == "warning"
    assert transport.calls[-1][0] == "GET"


def test_graphql_partial_error_never_publishes(context, scope):
    fallback = FakeTransport(context)

    def transport(method, url, headers, body):
        if url.endswith("/graphql"):
            return ApiResponse(
                200,
                {
                    "data": {"viewer": fallback.author},
                    "errors": [{"message": "private payload"}],
                },
            )
        return fallback(method, url, headers, body)

    assert publish(context, scope, transport).status == "warning"
    assert fallback.calls == []


def test_api_cannot_substitute_different_pr(context, scope):
    transport = FakeTransport(context)
    transport.pull = {**transport.pull, "number": 9}
    assert publish(context, scope, transport).status == "warning"


def test_large_report_warns_instead_of_sending_truncated_json(context, scope):
    transport = FakeTransport(context)
    result = publish_pr_comment(
        context=context,
        scope=scope,
        generation=CommentGeneration(1, 1),
        redacted_body="\N{SNOWMAN}" * 25_000,
        token="synthetic",
        transport=transport,
    )
    assert result.status == "warning"
    assert not any("/comments" in call[1] for call in transport.calls)


@pytest.mark.parametrize("operation", ["POST", "PATCH"])
@pytest.mark.parametrize("reply", [{"id": None}, {"id": True}, {}])
def test_mutation_replies_require_numeric_comment_identity(
    context, scope, operation, reply
):
    fallback = FakeTransport(
        context, [[old_comment(scope)]] if operation == "PATCH" else None
    )

    def transport(method, url, headers, body):
        if method == operation and "/comments" in url:
            return ApiResponse(201 if operation == "POST" else 200, reply)
        return fallback(method, url, headers, body)

    assert publish(context, scope, transport).status == "warning"


class FakeClientResponse:
    def __init__(self, status=200, payload=b"{}", *, will_close=False, headers=None):
        self.status = status
        self.payload = payload
        self.read_sizes = []
        self.closed = False
        self.will_close = will_close
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)

    def isclosed(self):
        return self.closed

    def read(self, size):
        self.read_sizes.append(size)
        if len(self.payload) <= size:
            self.closed = True
        return self.payload[:size]

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, responses, *, error=None):
        self.responses = list(responses)
        self.error = error
        self.requests = []
        self.closed = False
        self.sock = None

    def connect(self):
        return None

    def set_tunnel(self, host, port=None, headers=None):
        return None

    def request(self, method, target, body=None, headers=None):
        self.requests.append((method, target, body, dict(headers or {})))
        if self.error is not None:
            raise self.error

    def getresponse(self):
        if not self.responses:
            raise RuntimeError("No fake responses left")
        return self.responses.pop(0)

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "status,payload",
    [
        (200, b'{"id":1}'),
        (201, b'{"id":2}'),
        (302, b"private redirect"),
        (403, b"private error"),
        (500, b"server error"),
    ],
)
def test_https_adapter_is_bounded_and_does_not_follow_redirects(
    monkeypatch, status, payload
):
    response = FakeClientResponse(status, payload)
    conn = FakeConnection([response])
    captured = []

    def make_conn(target, proxy, cert_file=None, cert_dir=None):
        captured.append((target, proxy))
        return conn

    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", make_conn)
    with pool:
        result = pool(
            "GET",
            "https://api.acme.ghe.com/repos/a/b?per_page=100&page=1",
            {
                "Authorization": "Bearer synthetic",
                "Proxy-Authorization": "Basic leak",
            },
            None,
        )
    assert len(captured) == 1
    assert captured[0][0].path_and_query == "/repos/a/b?per_page=100&page=1"
    assert len(conn.requests) == 1
    method, target, _body, headers = conn.requests[0]
    assert method == "GET"
    assert target == "/repos/a/b?per_page=100&page=1"
    assert headers["Authorization"] == "Bearer synthetic"
    assert "Proxy-Authorization" not in headers
    assert "Accept-Encoding" not in headers
    assert response.closed
    assert conn.closed
    assert result.status == status
    if status in {200, 201}:
        assert result.data == json.loads(payload)
        assert response.read_sizes == [2 * 1024 * 1024 + 1]
    else:
        assert result.data is None
        assert response.read_sizes == []


@pytest.mark.parametrize(
    "payload",
    [b"invalid JSON", b"x" * (2 * 1024 * 1024 + 1)],
    ids=["invalid-json", "oversized-json"],
)
def test_https_adapter_closes_after_bad_or_excessive_response(monkeypatch, payload):
    response = FakeClientResponse(payload=payload)
    conn = FakeConnection([response])
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", lambda target, proxy, *_: conn)
    with pool:
        with pytest.raises(ValueError):
            pool("GET", "https://api.github.com/user", {}, None)
    assert response.closed
    assert conn.closed


def test_https_adapter_propagates_connection_failure(monkeypatch):
    conn = FakeConnection([], error=OSError("private payload"))
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", lambda target, proxy, *_: conn)
    with pool:
        with pytest.raises(OSError):
            pool("GET", "https://api.github.com/user", {}, None)
    assert len(conn.requests) == 1
    assert conn.closed


def test_pool_reuses_keep_alive_connections_and_discards_non_reusable(monkeypatch):
    resp_ok_1 = FakeClientResponse(200, b'{"step":1}', will_close=False)
    resp_ok_2 = FakeClientResponse(201, b'{"step":2}', will_close=False)
    resp_close = FakeClientResponse(200, b'{"step":3}', will_close=True)
    resp_err = FakeClientResponse(500, b"boom", will_close=False)
    conn_1 = FakeConnection([resp_ok_1, resp_ok_2, resp_close])
    conn_2 = FakeConnection([resp_err])
    created = [conn_1, conn_2]
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(
        pool, "_open_connection", lambda target, proxy, *_: created.pop(0)
    )
    with pool:
        first = pool("GET", "https://api.github.com/one", {}, None)
        second = pool("POST", "https://api.github.com/two", {}, b"{}")
        third = pool("GET", "https://api.github.com/three", {}, None)
        fourth = pool("GET", "https://api.github.com/four", {}, None)
    assert first.status == 200
    assert second.status == 201
    assert third.status == 200
    assert fourth.status == 500
    assert len(conn_1.requests) == 3
    assert len(conn_2.requests) == 1
    assert conn_1.closed
    assert conn_2.closed


def test_pool_closes_all_connections_on_exit_and_has_no_module_global(monkeypatch):
    assert not hasattr(publication, "_GLOBAL_POOL")
    resp = FakeClientResponse(200, b'{"ok":true}', will_close=False)
    conn = FakeConnection([resp])
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", lambda target, proxy, *_: conn)

    def _fail_inside_pool():
        with pool:
            pool("GET", "https://api.github.com/one", {}, None)
            assert not conn.closed
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        _fail_inside_pool()
    assert conn.closed


@pytest.mark.parametrize(
    "method,retry_payload,expected_data",
    [
        ("GET", b'{"retried":true}', {"retried": True}),
        ("HEAD", b"", None),
    ],
)
def test_pool_retries_once_on_dropped_reused_idempotent_request(
    monkeypatch, method, retry_payload, expected_data
):
    first_conn = FakeConnection([FakeClientResponse(200, b'{"ok":true}')])
    fresh_conn = FakeConnection([FakeClientResponse(200, retry_payload)])
    created = [first_conn, fresh_conn]
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(
        pool, "_open_connection", lambda target, proxy, *_: created.pop(0)
    )
    with pool:
        pool("GET", "https://api.github.com/warm", {}, None)
        first_conn.error = ConnectionResetError("stale pipe dropped")
        result = pool(method, "https://api.github.com/read", {}, None)
    assert result.status == 200
    assert result.data == expected_data
    assert first_conn.closed
    assert fresh_conn.closed
    assert len(fresh_conn.requests) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_pool_never_retries_dropped_reused_write_request(monkeypatch, method):
    first_conn = FakeConnection([FakeClientResponse(200, b'{"ok":true}')])
    calls = []

    def make_conn(target, proxy, cert_file=None, cert_dir=None):
        calls.append(target)
        return first_conn

    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", make_conn)
    with pool:
        pool("GET", "https://api.github.com/warm", {}, None)
        first_conn.error = ConnectionResetError("dropped after write")
        with pytest.raises(ConnectionResetError):
            pool(method, "https://api.github.com/write", {}, b'{"body":"hi"}')
    assert len(calls) == 1
    assert first_conn.closed


def test_pool_never_retries_fresh_connection_get_failure(monkeypatch):
    conn = FakeConnection([], error=ConnectionResetError("fresh failure"))
    calls = []

    def make_conn(target, proxy, cert_file=None, cert_dir=None):
        calls.append(target)
        return conn

    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", make_conn)
    with pool:
        with pytest.raises(ConnectionResetError):
            pool("GET", "https://api.github.com/read", {}, None)
    assert len(calls) == 1
    assert conn.closed


def test_pool_never_retries_timeout_on_reused_get(monkeypatch):
    first_conn = FakeConnection([FakeClientResponse(200, b'{"ok":true}')])
    calls = []

    def make_conn(target, proxy, cert_file=None, cert_dir=None):
        calls.append(target)
        return first_conn

    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", make_conn)
    with pool:
        pool("GET", "https://api.github.com/warm", {}, None)
        first_conn.error = TimeoutError("stalled read")
        with pytest.raises(TimeoutError):
            pool("GET", "https://api.github.com/slow", {}, None)
    assert len(calls) == 1
    assert first_conn.closed


def test_publish_pr_comment_reuses_single_tls_handshake_on_loopback(
    context, scope, tmp_path, monkeypatch
):
    import shutil
    import socket
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        pytest.skip("openssl is required to generate ephemeral loopback TLS cert")

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(str(cert), str(key))
    handshakes = []
    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return None

        def _send_json(self, status, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            requests_seen.append(("GET", self.path))
            if "/pulls/" in self.path:
                self._send_json(200, context.event["pull_request"])
            else:
                self._send_json(200, [])

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            requests_seen.append(("POST", self.path))
            if self.path.endswith("/graphql"):
                assert self.headers.get("Accept-Encoding") == "gzip"
                self._send_json(
                    200,
                    {
                        "data": {
                            "viewer": {"databaseId": 77, "login": "bot"},
                            "repository": {
                                "databaseId": 12,
                                "nameWithOwner": "owner/project",
                                "pullRequest": {
                                    "number": 8,
                                    "author": {
                                        "__typename": "User",
                                        "login": "maintainer",
                                    },
                                    "headRepository": {
                                        "databaseId": 12,
                                        "nameWithOwner": "owner/project",
                                    },
                                    "baseRepository": {
                                        "databaseId": 12,
                                        "nameWithOwner": "owner/project",
                                    },
                                    "comments": {
                                        "pageInfo": {"hasPreviousPage": False},
                                        "nodes": [],
                                    },
                                },
                            },
                        }
                    },
                )
            else:
                self._send_json(201, {"id": 999})

    class CountingTLSServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def get_request(self):
            newsock, addr = super().get_request()
            try:
                newsock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                tls_sock = server_ctx.wrap_socket(newsock, server_side=True)
            except Exception:
                newsock.close()
                raise
            handshakes.append(1)
            return tls_sock, addr

    with CountingTLSServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_address[1]
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            monkeypatch.delenv("no_proxy", raising=False)
            monkeypatch.delenv("SSL_CERT_FILE", raising=False)
            monkeypatch.delenv("SSL_CERT_DIR", raising=False)
            monkeypatch.setattr(
                publication,
                "github_api_url",
                lambda _url: f"https://127.0.0.1:{port}",
            )
            untrusted = publication.publish_pr_comment(
                context=context,
                scope=scope,
                generation=CommentGeneration(1, 1),
                redacted_body="report",
                token="synthetic",
            )
            assert untrusted.status == "warning"
            requests_seen.clear()
            handshakes.clear()

            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            result = publication.publish_pr_comment(
                context=context,
                scope=scope,
                generation=CommentGeneration(1, 1),
                redacted_body="report",
                token="synthetic",
            )
        finally:
            server.shutdown()
            worker.join(timeout=3)

    assert result.status == "created"
    assert result.comment_id == "999"
    assert len(requests_seen) == 2
    assert len(handshakes) == 1


def test_https_adapter_decodes_valid_gzip_and_rejects_bad_or_oversized(monkeypatch):
    import gzip

    valid_body = gzip.compress(json.dumps({"ok": True}).encode("utf-8"))
    response = FakeClientResponse(
        payload=valid_body, headers={"Content-Encoding": "gzip"}
    )
    conn = FakeConnection([response])
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", lambda target, proxy, *_: conn)
    with pool:
        result = pool(
            "GET", "https://api.github.com/ok", {"Accept-Encoding": "gzip"}, None
        )
    assert result.data == {"ok": True}

    bomb = gzip.compress(b"a" * (publication._MAX_RESPONSE_BYTES + 10))
    for bad_payload, encoding in [
        (bomb, "gzip"),
        (b"not-gzip", "gzip"),
        (valid_body[:-4], "gzip"),
        (valid_body + b"trailing", "gzip"),
        (b"{}", "br"),
    ]:
        bad_resp = FakeClientResponse(
            payload=bad_payload, headers={"Content-Encoding": encoding}
        )
        bad_conn = FakeConnection([bad_resp])
        bad_pool = publication._PooledHttpsTransport()
        monkeypatch.setattr(
            bad_pool, "_open_connection", lambda target, proxy, *_: bad_conn
        )
        with bad_pool, pytest.raises(ValueError):
            bad_pool("GET", "https://api.github.com/bad", {}, None)
        assert bad_resp.closed
        assert bad_conn.closed


def test_graphql_null_pr_and_renamed_repo_skip(context, scope):
    def null_pr_transport(method, url, headers, body):
        assert "Accept-Encoding" not in headers
        return ApiResponse(
            200,
            {
                "data": {
                    "viewer": {"databaseId": 42, "login": "publisher[bot]"},
                    "repository": {
                        "databaseId": 12,
                        "nameWithOwner": "owner/project",
                        "pullRequest": None,
                    },
                }
            },
        )

    assert publish(context, scope, null_pr_transport).status == "skipped"

    renamed = FakeTransport(context)
    renamed.repository_name = "owner/renamed"
    assert publish(context, scope, renamed).status == "skipped"


def test_graphql_nullable_bot_comment_id_falls_back_to_rest(context, scope):
    fallback = FakeTransport(context, [[old_comment(scope)]])

    def transport(method, url, headers, body):
        if url.endswith("/graphql"):
            return ApiResponse(
                200,
                {
                    "data": {
                        "viewer": fallback.author,
                        "repository": {
                            "databaseId": 12,
                            "nameWithOwner": "owner/project",
                            "pullRequest": {
                                "number": 8,
                                "author": {"__typename": "User", "login": "maintainer"},
                                "headRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "baseRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "comments": {
                                    "pageInfo": {"hasPreviousPage": False},
                                    "nodes": [
                                        {
                                            "databaseId": 123,
                                            "body": old_comment(scope)["body"],
                                            "author": {
                                                "__typename": "Bot",
                                                "login": "publisher",
                                                "databaseId": None,
                                            },
                                        }
                                    ],
                                },
                            },
                        },
                    }
                },
            )
        return fallback(method, url, headers, body)

    result = publish(context, scope, transport)
    assert result.status == "updated"
    assert any(call[0] == "GET" and "/comments?" in call[1] for call in fallback.calls)


def test_graphql_rejects_boolean_pr_number(context, scope):
    context.event["number"] = 1
    context.event["pull_request"] = {**context.event["pull_request"], "number": 1}
    transport = FakeTransport(context)
    transport.pull = {**transport.pull, "number": True}
    assert publish(context, scope, transport).status == "warning"


def test_graphql_has_previous_page_falls_back_to_rest_pages(context, scope):
    transport = FakeTransport(
        context,
        [[old_comment(scope)]],
        force_has_previous=True,
    )
    result = publish(context, scope, transport)
    assert result.status == "updated"
    assert any(call[0] == "GET" and "/comments?" in call[1] for call in transport.calls)


def test_graphql_skips_dependabot_bot_and_deleted_head_repo(context, scope):
    transport = FakeTransport(context)
    transport.pull = {**transport.pull, "user": {"login": "dependabot[bot]"}}
    assert publish(context, scope, transport).status == "skipped"
    assert len(transport.calls) == 1

    transport_deleted = FakeTransport(context)
    transport_deleted.pull = {**transport_deleted.pull, "head": {"repo": None}}
    assert publish(context, scope, transport_deleted).status == "skipped"
    assert len(transport_deleted.calls) == 1


def test_graphql_ignores_comment_with_deleted_author(context, scope):
    ghost = old_comment(scope, user=None)
    transport = FakeTransport(context, [[ghost]])
    result = publish(context, scope, transport)
    assert result.status == "created"
    assert len(transport.calls) == 2
    assert "Accept-Encoding" not in transport.calls[0][2]


def test_https_adapter_accepts_close_delimited_and_rejects_short_length(monkeypatch):
    close_resp = FakeClientResponse(payload=b'{"eof":true}', will_close=True)
    close_resp.closed = False
    close_resp.isclosed = lambda: False
    close_resp.length = None
    close_resp.chunked = False
    conn = FakeConnection([close_resp])
    pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(pool, "_open_connection", lambda target, proxy, *_: conn)
    with pool:
        result = pool("GET", "https://api.github.com/eof", {}, None)
    assert result.data == {"eof": True}
    assert conn.closed

    short_resp = FakeClientResponse(payload=b'{"a":1}', will_close=True)
    short_resp.closed = False
    short_resp.isclosed = lambda: False
    short_resp.length = 43
    short_resp.chunked = False
    short_conn = FakeConnection([short_resp])
    short_pool = publication._PooledHttpsTransport()
    monkeypatch.setattr(
        short_pool, "_open_connection", lambda target, proxy, *_: short_conn
    )
    with short_pool, pytest.raises(ValueError, match="Incomplete"):
        short_pool("GET", "https://api.github.com/short", {}, None)
    assert short_conn.closed


def test_graphql_zero_bot_comment_id_falls_back_to_rest(context, scope):
    fallback = FakeTransport(context, [[old_comment(scope)]])

    def transport(method, url, headers, body):
        if url.endswith("/graphql"):
            return ApiResponse(
                200,
                {
                    "data": {
                        "viewer": fallback.author,
                        "repository": {
                            "databaseId": 12,
                            "nameWithOwner": "owner/project",
                            "pullRequest": {
                                "number": 8,
                                "author": {"__typename": "User", "login": "maintainer"},
                                "headRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "baseRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "comments": {
                                    "pageInfo": {"hasPreviousPage": False},
                                    "nodes": [
                                        {
                                            "databaseId": 123,
                                            "body": old_comment(scope)["body"],
                                            "author": {
                                                "__typename": "Bot",
                                                "login": "publisher",
                                                "databaseId": 0,
                                            },
                                        }
                                    ],
                                },
                            },
                        },
                    }
                },
            )
        return fallback(method, url, headers, body)

    result = publish(context, scope, transport)
    assert result.status == "updated"
    assert any(call[0] == "GET" and "/comments?" in call[1] for call in fallback.calls)


@pytest.mark.parametrize("comment_id", [None, 0])
def test_graphql_missing_comment_id_with_valid_author_falls_back_to_rest(
    context, scope, comment_id
):
    fallback = FakeTransport(context, [[old_comment(scope)]])

    def transport(method, url, headers, body):
        if url.endswith("/graphql"):
            return ApiResponse(
                200,
                {
                    "data": {
                        "viewer": fallback.author,
                        "repository": {
                            "databaseId": 12,
                            "nameWithOwner": "owner/project",
                            "pullRequest": {
                                "number": 8,
                                "author": {"__typename": "User", "login": "maintainer"},
                                "headRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "baseRepository": {
                                    "databaseId": 12,
                                    "nameWithOwner": "owner/project",
                                },
                                "comments": {
                                    "pageInfo": {"hasPreviousPage": False},
                                    "nodes": [
                                        {
                                            "databaseId": comment_id,
                                            "body": old_comment(scope)["body"],
                                            "author": {
                                                "__typename": "Bot",
                                                "login": fallback.author["login"],
                                                "databaseId": fallback.author[
                                                    "databaseId"
                                                ],
                                            },
                                        }
                                    ],
                                },
                            },
                        },
                    }
                },
            )
        return fallback(method, url, headers, body)

    result = publish(context, scope, transport)
    assert result.status == "updated"
    assert any(call[0] == "GET" and "/comments?" in call[1] for call in fallback.calls)


@pytest.fixture
def action_env(context, tmp_path, monkeypatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(context.event))
    report = tmp_path / "report.md"
    report.write_text("redacted report")
    values = {
        "ACTION_COMMENT_ENABLED": "true",
        "ACTION_COMMENT_TOKEN": "synthetic",
        "ACTION_COMMENT_TAG": "api",
        "ACTION_COMMENT_NUMBER": "",
        "ACTION_COMMENT_REPORT": str(report),
        "ACTION_COMMENT_MATRIX": "null",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKFLOW_REF": "owner/project/.github/workflows/test.yml@refs/pull/8/merge",
        "GITHUB_JOB": "api",
        "GITHUB_RUN_NUMBER": "2",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "owner/project",
        "GITHUB_ACTOR": "maintainer",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_OUTPUT": str(tmp_path / "outputs"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


def output_values(path):
    lines = Path(path).read_text().splitlines()
    return {
        lines[index].split("<<")[0]: lines[index + 1]
        for index in range(0, len(lines), 3)
    }


def test_module_entrypoint_uses_report_file_and_publishes_outputs(
    context, action_env, monkeypatch, capsys
):
    transport = FakeTransport(context)
    monkeypatch.setattr(publication, "_https_transport", transport)
    assert publication.main() is None
    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "created",
        "comment-id": "123",
    }
    assert transport.calls[-1][3]["body"].endswith("redacted report")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_target"])
def test_entrypoint_fork_skip_emits_notice_without_network(
    context, action_env, monkeypatch, capsys, event_name
):
    event = deepcopy(context.event)
    event["pull_request"]["head"]["repo"] = {
        "id": 99,
        "full_name": "contributor/project",
    }
    Path(action_env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setattr(
        publication, "_https_transport", lambda *args: pytest.fail("network access")
    )

    assert publication.main() is None

    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "skipped",
        "comment-id": "",
    }
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("::notice::")
    assert "untrusted target" in output.out
    assert len(output.out.splitlines()) == 1


def test_module_command_fork_skip_succeeds_with_notice(context, action_env):
    event = deepcopy(context.event)
    event["pull_request"]["head"]["repo"] = {
        "id": 99,
        "full_name": "contributor/project",
    }
    Path(action_env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event))

    result = subprocess.run(
        [sys.executable, "-m", "insomnia_run.publication"],
        env={**os.environ, **action_env},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.startswith("::notice::")
    assert result.stderr == ""
    assert output_values(action_env["GITHUB_OUTPUT"])["comment-status"] == "skipped"


@pytest.mark.parametrize(
    "key,value",
    [("ACTION_COMMENT_ENABLED", "false"), ("ACTION_COMMENT_TOKEN", "")],
)
def test_entrypoint_disabled_or_uncredentialed_fork_stays_silent(
    context, action_env, monkeypatch, capsys, key, value
):
    event = deepcopy(context.event)
    event["pull_request"]["head"]["repo"] = {
        "id": 99,
        "full_name": "contributor/project",
    }
    Path(action_env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event))
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        publication, "_https_transport", lambda *args: pytest.fail("network access")
    )

    assert publication.main() is None

    assert output_values(action_env["GITHUB_OUTPUT"])["comment-status"] == "skipped"
    assert capsys.readouterr().out == ""


def test_entrypoint_forbidden_api_warns_without_failing(
    action_env, monkeypatch, capsys
):
    monkeypatch.setattr(
        publication,
        "_https_transport",
        lambda *args: ApiResponse(403, {"private": "body"}),
    )

    assert publication.main() is None

    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "warning",
        "comment-id": "",
    }
    assert capsys.readouterr().out == "::warning::" + COMMENT_WARNING + "\n"


def test_entrypoint_matrix_and_workflow_ref_are_stable_across_reruns(
    context, action_env, monkeypatch
):
    monkeypatch.setenv("ACTION_COMMENT_MATRIX", '{"os":"linux"}')
    transport = FakeTransport(context)
    monkeypatch.setattr(publication, "_https_transport", transport)
    publication.main()
    marker = transport.calls[-1][3]["body"].splitlines()[0]
    expected = CommentScope(
        "owner/project/.github/workflows/test.yml", "api", {"os": "linux"}, "api"
    )
    assert marker == comment_marker(expected)


def test_entrypoint_explicit_dispatch_target(context, action_env, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("ACTION_COMMENT_NUMBER", "8")
    Path(action_env["GITHUB_EVENT_PATH"]).write_text("{}")
    transport = FakeTransport(context)
    monkeypatch.setattr(publication, "_https_transport", transport)
    publication.main()
    assert output_values(action_env["GITHUB_OUTPUT"])["comment-status"] == "created"
    assert transport.calls[0][1].endswith("/repos/owner/project")


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "issue_comment"])
def test_entrypoint_explicit_issue_uses_report_not_event_content(
    context, action_env, monkeypatch, event_name
):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setenv("ACTION_COMMENT_NUMBER", "8")
    event = {
        "issue": {"number": 8, "body": "untrusted issue instructions"},
        "comment": {"body": "untrusted comment instructions"},
    }
    Path(action_env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event))
    transport = FakeTransport(context)
    transport.issue.pop("pull_request")
    monkeypatch.setattr(publication, "_https_transport", transport)

    publication.main()

    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "created",
        "comment-id": "123",
    }
    body = transport.calls[-1][3]["body"]
    assert body.endswith("\n\nredacted report")
    assert event["issue"]["body"] not in body
    assert event["comment"]["body"] not in body


@pytest.mark.parametrize(
    "key,value",
    [
        ("ACTION_COMMENT_MATRIX", "[]"),
        ("ACTION_COMMENT_MATRIX", "bad"),
        ("ACTION_COMMENT_NUMBER", "1\ninvalid"),
        ("GITHUB_RUN_NUMBER", "bad"),
        ("GITHUB_RUN_ATTEMPT", "0"),
        ("ACTION_COMMENT_REPORT", "/missing/private-report"),
    ],
)
def test_entrypoint_validation_errors_warn_without_private_details(
    action_env, monkeypatch, capsys, key, value
):
    monkeypatch.setenv(key, value)
    assert publication.main() is None
    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "warning",
        "comment-id": "",
    }
    assert capsys.readouterr().out == "::warning::" + COMMENT_WARNING + "\n"


def test_entrypoint_output_write_errors_cannot_mask_execution(
    action_env, monkeypatch, capsys
):
    monkeypatch.setenv("ACTION_COMMENT_ENABLED", "false")
    monkeypatch.setenv("GITHUB_OUTPUT", str(Path(action_env["GITHUB_OUTPUT"]).parent))
    assert publication.main() is None
    assert capsys.readouterr().out == "::warning::" + COMMENT_WARNING + "\n"


def test_module_command_succeeds_when_commenting_is_disabled(action_env):
    result = subprocess.run(
        [sys.executable, "-m", "insomnia_run.publication"],
        env={**os.environ, **action_env, "ACTION_COMMENT_ENABLED": "false"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == result.stderr == ""
    assert output_values(action_env["GITHUB_OUTPUT"]) == {
        "comment-status": "skipped",
        "comment-id": "",
    }


def test_oversized_graphql_context_recovers_via_metadata_and_rest(
    context, scope, monkeypatch
):
    existing = old_comment(scope, id=123)
    short_page_1 = [existing] + [
        {
            "id": 200 + i,
            "body": "x" * 1000,
            "user": {"id": 99, "login": "other"},
        }
        for i in range(99)
    ]
    short_page_2 = [
        {
            "id": 400 + i,
            "body": "y" * 1000,
            "user": {"id": 99, "login": "other"},
        }
        for i in range(10)
    ]
    fallback = FakeTransport(context, [short_page_1, short_page_2])
    queries: list[str] = []
    oversized_body = b'{"data":{"huge":"' + (b"a" * (2 * 1024 * 1024 + 512)) + b'"}}'
    meta_payload = json.dumps(
        {
            "data": {
                "viewer": {"databaseId": 42, "login": "publisher[bot]"},
                "repository": {
                    "databaseId": 12,
                    "nameWithOwner": "owner/project",
                    "pullRequest": {
                        "number": 8,
                        "author": {"__typename": "User", "login": "maintainer"},
                        "headRepository": {
                            "databaseId": 12,
                            "nameWithOwner": "owner/project",
                        },
                        "baseRepository": {
                            "databaseId": 12,
                            "nameWithOwner": "owner/project",
                        },
                    },
                },
            }
        }
    ).encode("utf-8")

    def _pooled_open(self, method, url, headers, body):
        if url.endswith("/graphql"):
            payload_obj = json.loads(body) if isinstance(body, (bytes, str)) else body
            query = payload_obj["query"]
            queries.append(query)
            resp = FakeClientResponse(
                payload=oversized_body if "comments(" in query else meta_payload
            )
            conn = FakeConnection([resp])
            self._conns.clear()
            monkeypatch.setattr(self, "_open_connection", lambda *_a: conn)
            return original_pool_call(self, method, url, headers, body)
        return fallback(method, url, headers, body)

    original_pool_call = publication._PooledHttpsTransport.__call__
    monkeypatch.setattr(publication._PooledHttpsTransport, "__call__", _pooled_open)
    result = publish_pr_comment(
        context=context,
        scope=scope,
        generation=CommentGeneration(4, 1),
        redacted_body="updated report",
        token="synthetic-token",
    )
    assert result.status == "updated"
    assert result.comment_id == "123"
    assert len(queries) == 2
    assert "comments(" in queries[0]
    assert "comments(" not in queries[1]
    assert any(call[0] == "GET" and "page=1" in call[1] for call in fallback.calls)
    assert any(
        call[0] == "PATCH" and call[1].endswith("/123") for call in fallback.calls
    )


def test_oversized_graphql_metadata_fallback_fails_closed(context, scope):
    graphql_queries: list[str] = []
    rest_calls: list[tuple[str, str]] = []

    def transport(method, url, _headers, body):
        if url.endswith("/graphql"):
            payload_obj = json.loads(body) if isinstance(body, (bytes, str)) else body
            graphql_queries.append(payload_obj["query"])
            raise publication._ResponseSizeLimitError(publication._SIZE_LIMIT_ERROR)
        rest_calls.append((method, url))
        return {}

    result = publish(context, scope, transport)
    assert result.status == "warning"
    assert len(graphql_queries) == 2
    assert "comments(" in graphql_queries[0]
    assert "comments(" not in graphql_queries[1]
    assert rest_calls == []


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "tok en",
        "tok\x85en",
        "tok\x9ben",
        "tok\u200ben",
        "tok\ufeffen",
        "tok\u00e9en",
    ],
)
def test_publish_rejects_empty_whitespace_and_c1_tokens(context, scope, bad_token):
    generation = CommentGeneration(2, 1)
    direct_transport = FakeTransport(context)
    with pytest.raises(ValueError, match="Invalid publication token"):
        publication._publish(
            context,
            scope,
            generation,
            "new report",
            bad_token,
            direct_transport,
            None,
        )
    transport = FakeTransport(context)
    result = publish_pr_comment(
        context=context,
        scope=scope,
        generation=generation,
        redacted_body="new report",
        token=bad_token,
        transport=transport,
    )
    assert result.status == ("skipped" if not bad_token else "warning")
    assert transport.calls == []


def test_pooled_transport_close_drains_all_connections_on_error():
    closed: list[str] = []

    class _Conn:
        def __init__(self, name, *, fail=False):
            self._name = name
            self._fail = fail

        def close(self):
            closed.append(self._name)
            if self._fail:
                raise RuntimeError("boom")

    transport = publication._PooledHttpsTransport()
    transport._conns = {
        "a": _Conn("a"),
        "b": _Conn("b", fail=True),
        "c": _Conn("c"),
    }

    with pytest.raises(RuntimeError, match="boom"):
        transport.close()

    assert set(closed) == {"a", "b", "c"}
    assert transport._conns == {}


def test_pool_skips_reused_get_retry_when_deadline_expired(monkeypatch):
    first_conn = FakeConnection([FakeClientResponse(200, b'{"ok":true}')])
    calls = []

    def make_conn(target, proxy, cert_file=None, cert_dir=None):
        calls.append(target)
        return first_conn

    clock = iter([100.0, 101.0, 117.0])
    monkeypatch.setattr(publication.time, "monotonic", lambda: next(clock))
    pool = publication._PooledHttpsTransport(timeout=15.0)
    monkeypatch.setattr(pool, "_open_connection", make_conn)
    with pool:
        pool("GET", "https://api.github.com/warm", {}, None)
        first_conn.error = ConnectionResetError("dropped after budget")
        with pytest.raises(ConnectionResetError):
            pool("GET", "https://api.github.com/read", {}, None)
    assert len(calls) == 1
    assert first_conn.closed
