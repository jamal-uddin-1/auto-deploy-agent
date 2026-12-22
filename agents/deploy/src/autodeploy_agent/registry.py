"""Read tags and digests from a container registry (OCI distribution API).

Works with any registry that uses the standard token flow: GHCR, Docker Hub,
GitLab, Harbor, a local registry:2, and others.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urljoin

import httpx

MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
MAX_PAGES = 50


class RegistryError(Exception):
    """The registry could not be reached, refused the login, or sent nonsense."""


class Registry(Protocol):
    def list_tags(self) -> list[str]: ...

    def digest(self, tag: str) -> str | None: ...


def split_image(image: str) -> tuple[str, str]:
    """ "ghcr.io/org/app" -> ("ghcr.io", "org/app"); "nginx" -> Docker Hub "library/nginx"."""
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first, rest
    repo = image if "/" in image else f"library/{image}"
    return "registry-1.docker.io", repo


def _parse_challenge(header: str) -> tuple[str, dict[str, str]]:
    scheme, _, params = header.partition(" ")
    values = dict(re.findall(r'(\w+)="([^"]*)"', params))
    return scheme.lower(), values


@dataclass
class RegistryClient:
    image: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=30.0))
    scheme: str = "https"

    def __post_init__(self) -> None:
        self.host, self.repository = split_image(self.image)
        self._auth_header: str | None = None
        self._authenticated = False

    @property
    def base(self) -> str:
        return f"{self.scheme}://{self.host}"

    # --- auth -----------------------------------------------------------
    def _authenticate(self) -> None:
        if self._authenticated:
            return
        try:
            probe = self.http.get(f"{self.base}/v2/")
        except httpx.HTTPError as exc:
            raise RegistryError(f"Could not reach {self.host}: {exc}") from exc
        if probe.status_code == 200:
            self._authenticated = True
            return
        if probe.status_code != 401:
            raise RegistryError(f"{self.host} answered {probe.status_code} to /v2/")
        scheme, params = _parse_challenge(probe.headers.get("www-authenticate", ""))
        if scheme == "basic":
            if not self.username:
                raise RegistryError(f"{self.host} needs a login and none is configured")
            raw = f"{self.username}:{self.password or ''}".encode()
            self._auth_header = "Basic " + base64.b64encode(raw).decode()
            self._authenticated = True
            return
        if scheme != "bearer" or "realm" not in params:
            raise RegistryError(f"{self.host} sent an auth challenge the agent does not understand")
        query = {"scope": f"repository:{self.repository}:pull"}
        if "service" in params:
            query["service"] = params["service"]
        auth = httpx.BasicAuth(self.username, self.password or "") if self.username else None
        try:
            resp = self.http.get(params["realm"], params=query, auth=auth)
        except httpx.HTTPError as exc:
            raise RegistryError(f"Could not reach the token service of {self.host}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise RegistryError(
                f"Registry refused the login. The token needs read access to {self.image}"
                " (for GHCR: a classic token with the read:packages scope)."
            )
        if resp.status_code != 200:
            raise RegistryError(f"Token service of {self.host} answered {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise RegistryError(f"Token service of {self.host} sent no JSON") from exc
        token = body.get("token") or body.get("access_token")
        if not token:
            raise RegistryError("Registry sent no token.")
        self._auth_header = f"Bearer {token}"
        self._authenticated = True

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(extra or {})
        if self._auth_header:
            headers["Authorization"] = self._auth_header
        return headers

    # --- API ------------------------------------------------------------
    def list_tags(self) -> list[str]:
        self._authenticate()
        url: str | None = f"{self.base}/v2/{self.repository}/tags/list?n=1000"
        tags: list[str] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            try:
                resp = self.http.get(url, headers=self._headers())
            except httpx.HTTPError as exc:
                raise RegistryError(f"Could not list the tags of {self.image}: {exc}") from exc
            if resp.status_code == 404:
                raise RegistryError(f"{self.image} does not exist, or the token can't see it")
            if resp.status_code != 200:
                raise RegistryError(
                    f"Could not list the tags of {self.image}: HTTP {resp.status_code}"
                )
            try:
                page = resp.json().get("tags") or []
            except (ValueError, AttributeError) as exc:
                raise RegistryError(f"{self.host} sent an invalid tag list") from exc
            tags.extend(t for t in page if isinstance(t, str))
            url = self._next_page(resp)
        return tags

    def _next_page(self, resp: httpx.Response) -> str | None:
        link = resp.headers.get("link")
        if not link:
            return None
        match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', link)
        return urljoin(f"{self.base}/", match.group(1)) if match else None

    def digest(self, tag: str) -> str | None:
        """The manifest digest of a tag, or None if the registry doesn't say."""
        self._authenticate()
        try:
            resp = self.http.head(
                f"{self.base}/v2/{self.repository}/manifests/{tag}",
                headers=self._headers({"Accept": MANIFEST_TYPES}),
            )
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return resp.headers.get("docker-content-digest")
