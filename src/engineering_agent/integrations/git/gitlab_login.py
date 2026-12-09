"""GitLab password sign-in. A phone code is submitted only when GitLab asks for one."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from engineering_agent.core.errors import IntegrationAuthError, OtpRequired

_MAX_PROJECT_PAGES = 5


@dataclass(frozen=True)
class GitLabSession:
    credential: str
    scheme: str
    projects: tuple[tuple[str, str], ...]


def gitlab_sign_in(
    *,
    base_url: str,
    username: str,
    password: str,
    otp: str | None,
    client: httpx.Client | None = None,
    timeout: float = 30.0,
) -> GitLabSession:
    root = base_url.rstrip("/")
    owns_client = client is None
    http = client or httpx.Client(base_url=root, timeout=httpx.Timeout(timeout), follow_redirects=False)
    try:
        page = http.get("/users/sign_in")
        _reject_transport(page)
        response = http.post(
            "/users/sign_in",
            data={
                "authenticity_token": _csrf(page.text),
                "user[login]": username,
                "user[password]": password,
                "user[remember_me]": "1",
            },
        )
        if _needs_otp(response) and not otp:
            raise OtpRequired("GitLab is waiting for the code from your phone.")
        if _needs_otp(response):
            response = http.post(
                "/users/sign_in",
                data={
                    "authenticity_token": _csrf(response.text),
                    "user[otp_attempt]": otp,
                    "user[remember_me]": "1",
                },
            )
        if response.status_code not in {302, 303} or _needs_otp(response):
            raise IntegrationAuthError("GitLab rejected that sign-in.")
        user = http.get("/api/v4/user")
        if user.status_code in {401, 403}:
            raise IntegrationAuthError("GitLab signed in but did not open the API.")
        _reject_transport(user)
        credential = _cookie_header(http)
        if not credential:
            raise IntegrationAuthError("GitLab did not keep the sign-in.")
        return GitLabSession(
            credential=credential, scheme="cookie", projects=_projects(http)
        )
    finally:
        if owns_client:
            http.close()


def _needs_otp(response: httpx.Response) -> bool:
    return response.status_code == 200 and 'name="user[otp_attempt]"' in response.text


def _csrf(html: str) -> str:
    marker = 'name="authenticity_token" value="'
    start = html.find(marker)
    if start < 0:
        raise IntegrationAuthError("GitLab did not return a sign-in form.")
    start += len(marker)
    end = html.find('"', start)
    return html[start:end]


def _cookie_header(client: httpx.Client) -> str:
    return "; ".join(f"{cookie.name}={cookie.value}" for cookie in client.cookies.jar)


def _projects(client: httpx.Client) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for page in range(1, _MAX_PROJECT_PAGES + 1):
        response = client.get(
            "/api/v4/projects",
            params={
                "membership": "true",
                "simple": "true",
                "per_page": "100",
                "page": str(page),
                "order_by": "last_activity_at",
            },
        )
        if response.status_code in {401, 403}:
            break
        _reject_transport(response)
        payload = response.json()
        if not isinstance(payload, list) or not payload:
            break
        for item in payload:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path_with_namespace") or "")
            if path:
                found.append((path, str(item.get("http_url_to_repo") or "")))
        if not response.headers.get("x-next-page"):
            break
    return tuple(found)


def _reject_transport(response: httpx.Response) -> None:
    if response.status_code >= 500:
        raise IntegrationAuthError("GitLab did not answer.")
