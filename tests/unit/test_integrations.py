"""Provider and vendor adapters, using recorded fixtures and local fakes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from engineering_agent.application.commands import CommandRunner, scrubbed_env, validate_argv
from engineering_agent.application.knowledge import (
    HashEmbedder,
    chunk_text,
    reciprocal_rank_fusion,
    visible_to_workspace,
)
from engineering_agent.application.patches import apply_unified_diff
from engineering_agent.core.errors import OtpRequired, PermissionDenied, PolicyError, RateLimited
from engineering_agent.core.redaction import REDACTED
from engineering_agent.domain.enums import MetricKind, Permission, Role
from engineering_agent.domain.git import ChangedFile, ChangeRequest
from engineering_agent.domain.llm import Message, ToolSpec
from engineering_agent.integrations.git.budget import estimate_tokens, select_patches
from engineering_agent.integrations.git.github import GitHubClient
from engineering_agent.integrations.git.gitlab import GitLabClient
from engineering_agent.integrations.git.gitlab_login import gitlab_sign_in
from engineering_agent.integrations.grafana.client import GrafanaClient
from engineering_agent.integrations.graylog.client import GraylogClient
from engineering_agent.integrations.jira.client import JiraClient
from engineering_agent.integrations.mcp.client import McpClient
from engineering_agent.integrations.sentry.client import SentryClient
from engineering_agent.llm.catalog import GROK_4_7, OPENAI_COMPATIBLE
from engineering_agent.llm.openai_chat import OpenAIChatAdapter
from engineering_agent.llm.xai_responses import XAIResponsesAdapter
from engineering_agent.tools.brain import brain_tools
from engineering_agent.tools.git_tools import git_tools
from engineering_agent.tools.port import WorkspaceContext
from engineering_agent.tools.registry import select_tools

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "contract" / "fixtures"
SECRET = "AKIAIOSFODNN7EXAMPLE"


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_xai_adapter_sends_stateless_tool_call() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode()))
        return httpx.Response(200, json=_load("xai/responses_tool_call.json"))

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.x.ai/v1")
    adapter = XAIResponsesAdapter(
        api_key="xai-test-key-value", client=client, sleeper=lambda _: None
    )
    result = adapter.complete(
        model=GROK_4_7,
        messages=[Message(role="user", content="hi")],
        tools=[
            ToolSpec(
                name="fixture_lookup",
                description="read",
                parameters={"type": "object"},
                permission=Permission.read,
            )
        ],
        response_model=None,
        timeout_s=5,
    )
    assert seen[0]["store"] is False
    tool = seen[0]["tools"]
    assert isinstance(tool, list)
    assert tool[0]["name"] == "fixture_lookup"
    assert "function" not in tool[0]
    assert result.tool_calls[0].name == "fixture_lookup"


def test_xai_retries_then_raises_rate_limited() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        calls["n"] += 1
        return httpx.Response(429, headers={"retry-after": "0"})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.x.ai/v1")
    adapter = XAIResponsesAdapter(
        api_key="xai-test-key-value", client=client, sleeper=lambda _: None
    )
    with pytest.raises(RateLimited):
        adapter.complete(
            model=GROK_4_7,
            messages=[Message(role="user", content="hi")],
            tools=None,
            response_model=None,
            timeout_s=5,
        )
    assert calls["n"] == 3


def test_openai_chat_adapter_reads_fixture() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        assert body["tools"][0]["type"] == "function"
        return httpx.Response(200, json=_load("openai/chat_tool_call.json"))

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:11434/v1"
    )
    adapter = OpenAIChatAdapter(
        api_key="local",
        base_url="http://127.0.0.1:11434/v1",
        client=client,
        sleeper=lambda _: None,
    )
    result = adapter.complete(
        model=OPENAI_COMPATIBLE,
        messages=[Message(role="user", content="hi")],
        tools=[
            ToolSpec(
                name="fixture_lookup",
                description="read",
                parameters={"type": "object"},
                permission=Permission.read,
            )
        ],
        response_model=None,
        timeout_s=5,
    )
    assert result.tool_calls[0].arguments["key"] == "token"


def test_openai_chat_adapter_ignores_trailing_done_marker() -> None:
    body = (
        '{"id":"chatcmpl-test","choices":[{"finish_reason":"stop",'
        '"message":{"role":"assistant","content":"pong"}}],'
        '"usage":{"prompt_tokens":3,"completion_tokens":1}}data: [DONE]\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://gateway/v1")
    adapter = OpenAIChatAdapter(
        api_key="local", base_url="http://gateway/v1", client=client, sleeper=lambda _: None
    )
    result = adapter.complete(
        model=OPENAI_COMPATIBLE,
        messages=[Message(role="user", content="hi")],
        tools=[],
        response_model=None,
        timeout_s=5,
    )
    assert result.message.content == "pong"
    assert result.usage.input_tokens == 3


def test_diff_budget_and_review_tool_registration() -> None:
    big = "x" * 120_000
    selected, skipped = select_patches(
        [ChangedFile(path="a.py", patch="print('ok')"), ChangedFile(path="b.py", patch=big)],
        24_000,
    )
    assert estimate_tokens(big) > 24_000
    assert [item.path for item in selected] == ["a.py"]
    assert skipped == ["b.py"]

    class Host:
        pass

    tools = git_tools(Host())  # type: ignore[arg-type]
    read_only = {tool.name for tool in select_tools(Role.reviewer, tools, writes_enabled=False)}
    writable = {tool.name for tool in select_tools(Role.reviewer, tools, writes_enabled=True)}
    assert "publish_review_comment" not in read_only
    assert "publish_review_comment" in writable
    assert all(tool.permission != Permission.admin for tool in tools)


def test_comment_tool_uses_the_bound_change_request() -> None:
    class Host:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        def publish_review_comment(self, external_id: str, number: str, body: str) -> object:
            self.calls.append((external_id, number, body))
            from engineering_agent.domain.git import ReviewComment

            return ReviewComment(id="1", body=body)

    host = Host()
    tool = next(item for item in git_tools(host) if item.name == "publish_review_comment")  # type: ignore[arg-type]
    result = tool.execute(
        WorkspaceContext(
            workspace_id=uuid4(),
            data_dir="/tmp",
            binding={"repository_id": "acme/payments", "change_request_id": "125"},
        ),
        {"body": "Please add a test", "change_request_id": "999"},
    )
    assert result == "Please add a test"
    assert host.calls == [("acme/payments", "125", "Please add a test")]


def test_github_allowlist_blocks_http_and_reads_fixtures() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/repos/acme/payments":
            return httpx.Response(200, json=_load("github/repo.json"))
        if request.url.path == "/repos/acme/payments/pulls/125":
            return httpx.Response(200, json=_load("github/pull.json"))
        if request.url.path == "/repos/acme/payments/pulls/125/files":
            return httpx.Response(200, json=_load("github/files.json"))
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.github.com")
    blocked = GitHubClient(token="github-token", allowlist=frozenset(), client=client)
    with pytest.raises(PermissionDenied):
        blocked.get_repository("acme/payments")
    assert seen == []
    allowed = GitHubClient(
        token="github-token", allowlist=frozenset({"acme/payments"}), client=client
    )
    change = allowed.get_change_request("acme/payments", "125")
    assert isinstance(change, ChangeRequest)
    assert change.files[0].path == "app.py"


def test_brain_lists_and_calls_a_knowledge_tool() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer brain-token"
        body = json.loads(request.content.decode())
        if body["method"] == "initialize":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2024-11-05"}}
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "list_services",
                                "description": "List reviewed services.",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": "token brain-token"}]},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://brain.example")
    brain = McpClient(base_url="https://brain.example/mcp", token="brain-token", client=client)
    tools = brain_tools(brain)
    assert tools[0].name == "brain_list_services"
    selected = select_tools(Role.engineer, tools, writes_enabled=False)
    assert [tool.name for tool in selected] == ["brain_list_services"]
    answer = tools[0].execute(
        WorkspaceContext(workspace_id=uuid4(), data_dir=".", binding={}), {}
    )
    assert "brain-token" not in answer
    assert REDACTED in answer


def test_gitlab_uses_private_token_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["private-token"] == "gitlab-token"
        if request.url.path.endswith("/changes"):
            return httpx.Response(200, json=_load("gitlab/changes.json"))
        if "/merge_requests/" in request.url.path:
            return httpx.Response(200, json=_load("gitlab/merge_request.json"))
        return httpx.Response(200, json=_load("gitlab/project.json"))

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://gitlab.example/api/v4"
    )
    gitlab = GitLabClient(
        token="gitlab-token",
        allowlist=frozenset({"acme/payments"}),
        base_url="https://gitlab.example",
        client=client,
    )
    change = gitlab.get_change_request("acme/payments", "9")
    assert change.files[0].path == "app.py"
    assert not hasattr(gitlab, "merge")


def test_gitlab_sign_in_stops_for_the_phone_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text='<input name="authenticity_token" value="csrf">')
        return httpx.Response(
            200,
            text='<input name="authenticity_token" value="csrf2"><input name="user[otp_attempt]">',
        )

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://gitlab.example"
    )
    with pytest.raises(OtpRequired):
        gitlab_sign_in(
            base_url="https://gitlab.example",
            username="analyst",
            password="secret",
            otp=None,
            client=client,
        )


def test_gitlab_sign_in_keeps_the_session_after_the_phone_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/sign_in" and request.method == "GET":
            return httpx.Response(200, text='<input name="authenticity_token" value="csrf">')
        if request.url.path == "/users/sign_in":
            if b"otp_attempt" not in request.content:
                return httpx.Response(
                    200,
                    text='<input name="authenticity_token" value="csrf2"><input name="user[otp_attempt]">',
                )
            return httpx.Response(
                302,
                headers={"location": "/", "set-cookie": "_gitlab_session=abc; Path=/; HttpOnly"},
            )
        if request.url.path == "/api/v4/user":
            assert "abc" in request.headers.get("cookie", "")
            return httpx.Response(200, json={"id": 1})
        if request.url.path == "/api/v4/projects":
            return httpx.Response(
                200,
                json=[
                    {
                        "path_with_namespace": "group/app",
                        "http_url_to_repo": "https://gitlab.example/group/app.git",
                    }
                ],
            )
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://gitlab.example"
    )
    signed_in = gitlab_sign_in(
        base_url="https://gitlab.example",
        username="analyst",
        password="secret",
        otp="123456",
        client=client,
    )
    assert signed_in.scheme == "cookie"
    assert "_gitlab_session=abc" in signed_in.credential
    assert signed_in.projects == (("group/app", "https://gitlab.example/group/app.git"),)


def test_grafana_session_login_sends_the_cookie() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            body = json.loads(request.content.decode())
            assert body["user"] == "analyst"
            assert body["password"]
            return httpx.Response(
                200,
                json={"message": "Logged in"},
                headers={"set-cookie": "grafana_session=test-session; Path=/"},
            )
        assert "grafana_session=test-session" in request.headers["cookie"]
        return httpx.Response(
            200, json=[{"uid": "prom", "title": "API", "folderTitle": "Ops", "url": "/d/prom"}]
        )

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://grafana.example"
    )
    grafana = GrafanaClient(
        username="analyst",
        password="secret-value",
        base_url="https://grafana.example",
        datasource_allowlist=frozenset(),
        client=client,
    )
    found = grafana.search_dashboards("api")
    assert found[0].uid == "prom"


def test_grafana_refuses_unknown_datasource_without_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url.path)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://grafana.example"
    )
    grafana = GrafanaClient(
        token="grafana-token",
        base_url="https://grafana.example",
        datasource_allowlist=frozenset({"prom"}),
        client=client,
    )
    with pytest.raises(PermissionDenied):
        grafana.query(
            datasource_uid="other",
            kind=MetricKind.cpu,
            metric="node_cpu",
            service="payments",
            start=datetime.now(UTC),
            end=datetime.now(UTC),
        )


def test_graylog_basic_auth_uses_the_password_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Basic ")
        assert "secret-value" not in str(request.url)
        return httpx.Response(200, json={"version": "6.1.5"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://graylog.example"
    )
    graylog = GraylogClient(
        username="analyst",
        password="secret-value",
        base_url="https://graylog.example",
        client=client,
    )
    assert graylog.version() == "6.1.5"


def test_graylog_truncates_and_redacts() -> None:
    message = "boom " + SECRET + ("x" * 3000)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-requested-by"] == "engineering-agent"
        assert request.method == "POST"
        assert request.url.path == "/api/views/search/sync"
        body = {
            "results": {
                "query": {
                    "search_types": {
                        "messages": {
                            "messages": [
                                {"message": {"message": message, "source": "api", "level": "3"}}
                            ]
                        }
                    }
                }
            }
        }
        return httpx.Response(200, json=body)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://graylog.example"
    )
    graylog = GraylogClient(
        token="graylog-token", base_url="https://graylog.example", client=client
    )
    end = datetime.now(UTC)
    events = graylog.search(query="error", start=end - timedelta(hours=1), end=end)
    assert SECRET not in events[0].message
    assert REDACTED in events[0].message
    assert len(events[0].message) < 2500
    with pytest.raises(PolicyError):
        graylog.search(query="error", start=end - timedelta(hours=48), end=end)


def test_sentry_session_login_then_lists_organizations() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/auth/login/sentry/":
            return httpx.Response(
                200, text='<input name="csrfmiddlewaretoken" value="csrf-token">'
            )
        if request.method == "POST" and request.url.path == "/auth/login/sentry/":
            body = request.content.decode()
            assert "csrf-token" in body
            assert "password=secret" in body
            return httpx.Response(200, text="ok")
        if request.url.path == "/api/0/":
            return httpx.Response(200, json={"user": {"email": "user@example.com"}})
        if request.url.path == "/api/0/organizations/":
            return httpx.Response(200, json=[{"slug": "acme"}])
        raise AssertionError(request.url.path)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://sentry.example"
    )
    sentry = SentryClient(
        username="user@example.com",
        password="secret",
        organization="acme",
        project_allowlist=frozenset(),
        client=client,
    )
    assert sentry.organizations() == ["acme"]


def test_sentry_allowlist() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url.path)

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://sentry.io")
    sentry = SentryClient(
        token="sentry-token",
        organization="acme",
        project_allowlist=frozenset({"payments"}),
        client=client,
    )
    with pytest.raises(PermissionDenied):
        sentry.list_issues("other", "is:unresolved")


def test_command_allowlist_and_scrubbed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    monkeypatch.setenv("MASTER_KEY", "secret")
    env = scrubbed_env()
    assert "XAI_API_KEY" not in env
    assert "MASTER_KEY" not in env
    with pytest.raises(PolicyError):
        validate_argv(["rm", "-rf", "/"], frozenset())
    with pytest.raises(PolicyError):
        validate_argv(["git", "push", "--force", "origin", "feature"], frozenset())
    with pytest.raises(PolicyError):
        validate_argv(["git", "push", "origin", "main"], frozenset())
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: object) -> object:
        calls.append(argv)
        assert kwargs["shell"] is False
        env_value = kwargs["env"]
        assert isinstance(env_value, dict)
        assert "XAI_API_KEY" not in env_value
        from subprocess import CompletedProcess

        return CompletedProcess(argv, 0, stdout="ok", stderr="")

    command = CommandRunner(runner=runner)  # type: ignore[arg-type]
    with pytest.raises(PolicyError):
        command.run(["bash", "-c", "echo hi"], cwd=Path("."), root=Path(".").resolve())
    assert calls == []


def test_patch_and_fixture_isolation(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    (target / "hello.txt").write_text("old\n", encoding="utf-8")
    apply_unified_diff(target, "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+new\n")
    assert (target / "hello.txt").read_text(encoding="utf-8") == "new\n"
    with pytest.raises(PolicyError):
        apply_unified_diff(
            target, "--- a/hello.txt\n+++ b/../outside.txt\n@@ -1 +1 @@\n-old\n+new\n"
        )

    from engineering_agent.tools.fixtures import fixture_lookup

    first = tmp_path / "a"
    second = tmp_path / "b"
    (first / "fixtures").mkdir(parents=True)
    (second / "fixtures").mkdir(parents=True)
    (first / "fixtures" / "lookup.json").write_text(
        json.dumps({"token": "only-a"}), encoding="utf-8"
    )
    (second / "fixtures" / "lookup.json").write_text("{}", encoding="utf-8")
    assert fixture_lookup(WorkspaceContext(uuid4(), str(first), {}), {"key": "token"}) == "only-a"
    with pytest.raises(PolicyError):
        fixture_lookup(WorkspaceContext(uuid4(), str(second), {}), {"key": "../a"})


def test_knowledge_helpers() -> None:
    assert visible_to_workspace(scope="personal", workspace_id=None, active_workspace_id="a")
    assert not visible_to_workspace(scope="workspace", workspace_id="a", active_workspace_id="b")
    assert chunk_text("abcdefghij", size=4, overlap=1)[0] == "abcd"
    assert reciprocal_rank_fusion([["a", "b"], ["b", "c"]])[0] == "b"
    vectors = HashEmbedder().embed(["alpha", "beta"])
    assert len(vectors[0]) == 384
    assert vectors[0] != vectors[1]


def test_jira_stays_inside_the_project() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/auth/1/session":
            body = json.loads(request.content.decode())
            assert body["username"] == "smohebalizadeh"
            assert body["password"]
            return httpx.Response(
                200, json={"session": {"name": "JSESSIONID", "value": "test-session"}}
            )
        seen.append(request.url.path)
        assert "JSESSIONID=test-session" in request.headers["cookie"]
        return httpx.Response(
            200,
            json={
                "key": "SEL-2919",
                "fields": {
                    "summary": "Board card",
                    "status": {"name": "In Progress"},
                    "issuetype": {"name": "Story"},
                    "assignee": {"displayName": "Someone"},
                    "description": "password=hunter2",
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://jira.example")
    jira = JiraClient(
        username="smohebalizadeh",
        password="secret-value",
        base_url="https://jira.example",
        project_key="SEL",
        board_id=116,
        client=client,
    )
    issue = jira.get_issue("sel-2919")
    assert issue.key == "SEL-2919"
    assert "hunter2" not in issue.description
    assert seen == ["/rest/api/2/issue/SEL-2919"]
    with pytest.raises(PolicyError):
        jira.get_issue("OTHER-1")
    assert seen == ["/rest/api/2/issue/SEL-2919"]


def test_graylog_scopes_a_search_to_named_streams() -> None:
    import json as _json

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/streams":
            return httpx.Response(
                200,
                json={
                    "streams": [
                        {"id": "s-pay", "title": "payment"},
                        {"id": "s-tr", "title": "Trumpet Console log"},
                    ]
                },
            )
        seen["body"] = _json.loads(request.content)
        return httpx.Response(200, json={"results": {}})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://graylog.example"
    )
    graylog = GraylogClient(token="t", base_url="https://graylog.example", client=client)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    graylog.patterns(
        query="ERROR", start=now - timedelta(hours=1), end=now, streams=("trumpet console LOG", "s-pay")
    )
    body = seen["body"]
    assert isinstance(body, dict)
    assert body["queries"][0]["filter"] == {
        "type": "or",
        "filters": [{"type": "stream", "id": "s-tr"}, {"type": "stream", "id": "s-pay"}],
    }
    with pytest.raises(PolicyError):
        graylog.stream_ids(("missing",))
