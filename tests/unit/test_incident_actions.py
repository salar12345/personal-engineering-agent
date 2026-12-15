from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from engineering_agent.application.commands import CommandRunner
from engineering_agent.application.incident_actions import (
    Checkout,
    RepoTarget,
    branch_name,
    incident_brief,
    pick_repository,
    result_line,
)
from engineering_agent.core.errors import IntegrationError, PolicyError
from engineering_agent.integrations.jira.client import JiraClient
from engineering_agent.tools.port import WorkspaceContext
from engineering_agent.tools.repo_tools import REPO_EDIT, repo_tools

CTX = WorkspaceContext(workspace_id=UUID(int=1), data_dir="", binding={})
REPOS = [
    "projectcosta/payment",
    "projectcosta/trumpet",
    "isalehi/sheypoor-next",
    "projectcosta/sheypoor-next",
    "projectcosta/car-price",
]


def test_a_service_finds_its_own_repository_only() -> None:
    assert pick_repository("payment", REPOS) == "projectcosta/payment"
    assert pick_repository("trumpet-5-23", REPOS) == "projectcosta/trumpet"
    assert pick_repository("car_price", REPOS) == "projectcosta/car-price"
    # Two repositories share the name: guessing would push to the wrong one.
    assert pick_repository("sheypoor-next", REPOS) is None
    assert (
        pick_repository("sheypoor-next", REPOS, "projectcosta/sheypoor-next")
        == "projectcosta/sheypoor-next"
    )
    # A configured repository must still be on the allowlist.
    assert pick_repository("payment", REPOS, "someone/else") is None
    assert pick_repository("unknown", REPOS) is None


def test_branch_names_are_safe_and_never_a_default_branch() -> None:
    incident = UUID("12345678-0000-4000-8000-000000000000")
    name = branch_name(incident, "TypeError: 'NoneType' object is not subscriptable / views.py")
    assert name.startswith("agent/incident-12345678-")
    assert " " not in name and "'" not in name and ":" not in name and len(name) < 80
    assert branch_name(incident, "") == "agent/incident-12345678"


def test_the_result_line_comes_from_the_result_section() -> None:
    report = (
        "## Result\nPayment callbacks fail on a missing order id (confirmed).\n\n## Evidence\n- x"
    )
    assert result_line(report) == "Payment callbacks fail on a missing order id (confirmed)."
    assert result_line("**Result:** likely a Redis timeout\nmore") == "likely a Redis timeout"
    assert result_line("Just text") == "Just text"
    brief = incident_brief(
        {
            "service": "payment",
            "severity": "high",
            "title": "t",
            "findings": [
                {"source": "sentry", "summary": "boom", "current_count": 3, "previous_count": 1}
            ],
        }
    )
    assert "Service: payment" in brief and "[sentry] boom (now 3, before 1)" in brief


def test_repo_tools_stay_inside_the_checkout(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (root / "app" / "views.py").write_text(
        "def pay(order):\n    return order['id']\n", encoding="utf-8"
    )
    tools = {tool.name: tool for tool in repo_tools(root, writable=True)}

    assert "app/views.py" in tools["repo_list_files"].execute(CTX, {})
    assert ".git" not in tools["repo_list_files"].execute(CTX, {})
    assert "2:     return order['id']" in tools["repo_read_file"].execute(
        CTX, {"path": "app/views.py"}
    )
    assert "app/views.py:2:" in tools["repo_search"].execute(CTX, {"text": "ORDER['ID']"})
    for bad in ("../outside.py", "/etc/passwd", ".git/config"):
        with pytest.raises(PolicyError):
            tools["repo_read_file"].execute(CTX, {"path": bad})

    edit = tools[REPO_EDIT]
    with pytest.raises(PolicyError, match="exactly once"):
        edit.execute(CTX, {"path": "app/views.py", "old_text": "nothing", "new_text": "x"})
    edit.execute(
        CTX, {"path": "app/views.py", "old_text": "order['id']", "new_text": "order.get('id')"}
    )
    assert "order.get('id')" in (root / "app" / "views.py").read_text(encoding="utf-8")
    edit.execute(
        CTX, {"path": "tests/test_views.py", "old_text": "", "new_text": "def test(): pass\n"}
    )
    assert (root / "tests" / "test_views.py").exists()
    with pytest.raises(PolicyError):
        edit.execute(CTX, {"path": ".git/config", "old_text": "", "new_text": "evil"})

    read_only = {tool.name for tool in repo_tools(root, writable=False)}
    assert REPO_EDIT not in read_only


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_resolve_commits_and_pushes_only_a_new_branch(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    (seed / "app.py").write_text("value = 1\n", encoding="utf-8")
    for argv in (
        ["git", "add", "-A"],
        ["git", "commit", "-m", "seed"],
        ["git", "push", str(origin), "main"],
    ):
        subprocess.run(argv, cwd=seed, check=True, capture_output=True, env=env)

    work = tmp_path / "work"
    checkout = Checkout(
        CommandRunner(),
        work,
        RepoTarget(
            path="group/origin",
            clone_url=origin.as_uri(),
            web_url="https://git.example/group/origin",
        ),
    )
    assert checkout.clone() == "main"
    branch = "agent/incident-12345678-fix"
    checkout.start_branch(branch)
    assert checkout.changed() == ""
    (checkout.path / "app.py").write_text("value = 2\n", encoding="utf-8")
    assert checkout.changed()
    sha, _, stat = checkout.commit("fix(origin): value\n\nbody").partition("\n")
    assert len(sha) == 40 and "app.py" in stat
    checkout.push(branch)

    heads = subprocess.run(
        ["git", "ls-remote", "--heads", str(origin)], capture_output=True, text=True, check=True
    ).stdout
    assert f"{sha}\trefs/heads/{branch}" in heads
    assert (
        "refs/heads/main" in heads and sha not in heads.split("refs/heads/main")[0].splitlines()[-1]
    )

    # The default branch can never be pushed, whatever the branch name says.
    checkout._git("checkout", "main")
    with pytest.raises(PolicyError):
        checkout.push("main")
    checkout.remove()
    assert not work.exists()


def _jira(handler: object) -> JiraClient:
    def wrapped(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/auth/1/session":
            return httpx.Response(200, json={"session": {"name": "JSESSIONID", "value": "s"}})
        return handler(request)  # type: ignore[operator, no-any-return]

    client = httpx.Client(transport=httpx.MockTransport(wrapped), base_url="https://jira.example")
    return JiraClient(
        username="u",
        password="p",
        base_url="https://jira.example",
        project_key="SEL",
        board_id=1,
        client=client,
    )


def test_hand_off_creates_a_task_in_the_project_for_that_developer() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/2/user/assignable/search":
            assert request.url.params["project"] == "SEL"
            return httpx.Response(
                200,
                json=[
                    {"name": "rjokar", "displayName": "Reza Jokar", "active": True},
                    {"name": "gone", "displayName": "Left", "active": False},
                ],
            )
        if request.method == "POST" and request.url.path == "/rest/api/2/issue":
            sent.append(json.loads(request.content.decode()))
            return httpx.Response(201, json={"key": "SEL-77"})
        if request.url.path == "/rest/api/2/issue/SEL-77":
            return httpx.Response(
                200,
                json={
                    "key": "SEL-77",
                    "fields": {
                        "summary": "s",
                        "status": {"name": "To Do"},
                        "issuetype": {"name": "Task"},
                        "assignee": {"displayName": "Reza Jokar"},
                    },
                },
            )
        return httpx.Response(404)

    jira = _jira(handler)
    assert jira.assignable_users("reza") == [{"name": "rjokar", "display_name": "Reza Jokar"}]
    issue = jira.create_issue(summary="[payment]  Boom\n", description="details", assignee="rjokar")
    assert issue.key == "SEL-77" and issue.url == "https://jira.example/browse/SEL-77"
    fields = sent[0]["fields"]
    assert isinstance(fields, dict)
    assert fields["project"] == {"key": "SEL"}
    assert fields["assignee"] == {"name": "rjokar"}
    assert fields["issuetype"] == {"name": "Task"}
    assert fields["summary"] == "[payment] Boom"


def test_a_refused_jira_task_says_why() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "errorMessages": [],
                "errors": {"assignee": "User 'x' cannot be assigned issues."},
            },
        )

    with pytest.raises(IntegrationError, match="assignee: User 'x' cannot be assigned"):
        _jira(handler).create_issue(summary="s", description="d", assignee="x")
