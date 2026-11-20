"""Namespaces from git remotes. A remote on GitHub, or on one of the configured forge hosts,
becomes a repository namespace under its own owner. A configured owner narrows that host to
the owner's repositories; any other remote is refused rather than mapped.

Every repository namespace has one canonical spelling (`canonical_namespace`): GitHub and Gitea
resolve owner and repository case-insensitively, and with `github_is_mirror` a GitHub repository
is the forge's copy, so both remotes of one repository land in one namespace."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from urllib.parse import urlsplit

SCP_RE = re.compile(r"^(?:[\w.-]+@)?(?P<host>[\w.-]+):(?P<path>[^:]+)$")
REPOSITORY_RE = re.compile(r"(github|gitea)/([\w.-]+)/([\w.-]+)", re.IGNORECASE)


def canonical_namespace(ns: str, github_owner: str = "", forge_owner: str = "", github_is_mirror: bool = False) -> str:
    """`github/Octo/Tools` -> github/octo/tools; with `github_is_mirror` -> gitea/<forge owner>/tools.
    The owner changes as `normalize_remote` would map it: with `github_owner` set only that owner moves,
    to `forge_owner` (or itself when that is empty); unset, every owner moves and keeps its name.
    Anything that is not a repository namespace comes back unchanged."""
    m = REPOSITORY_RE.fullmatch(ns) if isinstance(ns, str) else None
    if not m:
        return ns
    family, owner, repo = (g.lower() for g in m.groups())
    if family == "github" and github_is_mirror:
        if not github_owner:
            family = "gitea"
        elif owner == github_owner.lower():
            family, owner = "gitea", (forge_owner or github_owner).lower()
    return f"{family}/{owner}/{repo}"


def canonicalizer(options: dict) -> Callable[[str], str]:
    """`canonical_namespace` under the add-on's options."""
    return partial(
        canonical_namespace,
        github_owner=str(options.get("github_owner") or ""),
        forge_owner=str(options.get("forge_owner") or ""),
        github_is_mirror=bool(options.get("github_is_mirror")),
    )


def normalize_remote(url: str, github_owner: str, forge_owner: str, forge_hosts: tuple[str, ...], github_is_mirror: bool = False) -> str | None:
    """`git@github.com:octo/tools.git` and its https/ssh forms -> github/octo/tools;
    `ssh://forge.example/octo/tools.git`, with forge.example in `forge_hosts` -> gitea/octo/tools.
    An empty owner accepts every owner on that host. None when the remote is not one of these.
    The result is canonical: lowercase, and a GitHub remote is the forge's when `github_is_mirror`."""
    url = url.strip()
    if not url:
        return None
    if "://" in url:
        parts = urlsplit(url)
        host, path = parts.hostname or "", parts.path
    else:
        m = SCP_RE.match(url)
        if not m:
            return None
        host, path = m.group("host"), m.group("path")
    host = host.lower()
    path = path.strip("/")
    path = path.split("?")[0].split("#")[0]
    if path.endswith(".git"):
        path = path[:-4]
    segments = [s for s in path.split("/") if s]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if not re.fullmatch(r"[\w.-]+", repo) or not re.fullmatch(r"[\w.-]+", owner):
        return None
    if host in ("github.com", "www.github.com"):
        family, wanted = "github", github_owner
    elif host in forge_hosts:
        family, wanted = "gitea", forge_owner
    else:
        return None
    if wanted and owner.lower() != wanted.lower():
        return None
    return canonical_namespace(f"{family}/{owner}/{repo}", github_owner, forge_owner, github_is_mirror)


MAX_NAMESPACE = 160  # GitHub's owner (39) and repository (100) limits fit
NAMESPACE_PATTERN = r"(?:global|github/[\w.-]+/[\w.-]+|gitea/[\w.-]+/[\w.-]+|projects/[\w.-]+|topics/[\w.-]+|local/[\w.-]+)"
NAMESPACE_RE = re.compile(NAMESPACE_PATTERN)
LEGACY_MARKDOWN_RE = re.compile(NAMESPACE_PATTERN.replace("/", "__") + r"\.md")


def valid_namespace(ns: str) -> bool:
    if not isinstance(ns, str) or len(ns) > MAX_NAMESPACE:
        return False
    return bool(NAMESPACE_RE.fullmatch(ns))


def is_legacy_markdown_name(name: str) -> bool:
    # Owner renames can leave stored namespaces longer than the API's input limit.
    return bool(LEGACY_MARKDOWN_RE.fullmatch(name))


def is_repository(ns: str) -> bool:
    return bool(re.fullmatch(r"(github|gitea)/[\w.-]+/[\w.-]+", ns or ""))


def scopes_for(namespace: str, project_links: dict[str, list[str]], topics: list[str]) -> list[str]:
    """Retrieval order: the namespace, its linked projects, the topics, global."""
    order = [namespace]
    for project, members in project_links.items():
        if namespace in members and f"projects/{project}" not in order:
            order.append(f"projects/{project}")
    order += [f"topics/{t}" for t in topics if f"topics/{t}" not in order]
    if "global" not in order:
        order.append("global")
    return order
