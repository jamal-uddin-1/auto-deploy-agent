from __future__ import annotations

import base64

import httpx
import pytest

from autodeploy_agent.registry import RegistryClient, RegistryError, split_image


def test_split_image() -> None:
    assert split_image("ghcr.io/org/app") == ("ghcr.io", "org/app")
    assert split_image("localhost:5000/app") == ("localhost:5000", "app")
    assert split_image("nginx") == ("registry-1.docker.io", "library/nginx")
    assert split_image("someuser/app") == ("registry-1.docker.io", "someuser/app")


def ghcr(handler_extra=None, *, token_status: int = 200):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/v2/":
            return httpx.Response(
                401,
                headers={
                    "www-authenticate": 'Bearer realm="https://ghcr.io/token",'
                    'service="ghcr.io",scope="repository:org/app:pull"'
                },
            )
        if path == "/token":
            return httpx.Response(token_status, json={"token": "T0K"})
        if handler_extra:
            return handler_extra(request)
        return httpx.Response(404)

    return seen, httpx.Client(transport=httpx.MockTransport(handler))


def test_token_flow_and_pagination() -> None:
    def tags(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer T0K"
        if request.url.params.get("last") == "1.1.0":
            return httpx.Response(200, json={"tags": ["1.2.0", "latest"]})
        return httpx.Response(
            200,
            json={"tags": ["1.0.0", "1.1.0"]},
            headers={"link": '</v2/org/app/tags/list?n=2&last=1.1.0>; rel="next"'},
        )

    seen, http = ghcr(tags)
    client = RegistryClient("ghcr.io/org/app", "bot", "pat", http=http)
    assert client.list_tags() == ["1.0.0", "1.1.0", "1.2.0", "latest"]

    token_request = next(r for r in seen if r.url.path == "/token")
    assert token_request.url.params["scope"] == "repository:org/app:pull"
    assert token_request.url.params["service"] == "ghcr.io"
    expected = "Basic " + base64.b64encode(b"bot:pat").decode()
    assert token_request.headers["authorization"] == expected


def test_refused_login() -> None:
    _, http = ghcr(token_status=403)
    with pytest.raises(RegistryError, match="refused the login"):
        RegistryClient("ghcr.io/org/app", "bot", "bad", http=http).list_tags()


def test_unknown_repository() -> None:
    _, http = ghcr(lambda r: httpx.Response(404))
    with pytest.raises(RegistryError, match="does not exist"):
        RegistryClient("ghcr.io/org/app", "bot", "pat", http=http).list_tags()


def test_unreachable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    http = httpx.Client(transport=httpx.MockTransport(boom))
    with pytest.raises(RegistryError, match="Could not reach"):
        RegistryClient("ghcr.io/org/app", http=http).list_tags()


def test_open_registry_and_digest() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/":
            return httpx.Response(200)
        if request.method == "HEAD":
            assert "application/vnd.oci.image.index.v1+json" in request.headers["accept"]
            return httpx.Response(200, headers={"docker-content-digest": "sha256:abc"})
        return httpx.Response(200, json={"tags": ["1.0.0"]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = RegistryClient("localhost:5000/app", http=http, scheme="http")
    assert client.list_tags() == ["1.0.0"]
    assert client.digest("1.0.0") == "sha256:abc"


def test_basic_auth_registry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/":
            return httpx.Response(401, headers={"www-authenticate": 'Basic realm="reg"'})
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(200, json={"tags": None})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert RegistryClient("reg.example.com/app", "u", "p", http=http).list_tags() == []
