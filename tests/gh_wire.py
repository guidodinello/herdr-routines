"""A stand-in for the `gh` binary, under the real `RealGhClient`.

It holds what GitHub knows and answers each command with **only the fields that command
asked for** (the `--json` list, or the words of the GraphQL query). A fake that returns a
field nobody asked for hides the bug of not asking for it.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from herdr_routines.github import RealGhClient

Json = dict[str, object]


def wire_check(name: str, conclusion: str | None, *, status: str = "COMPLETED") -> Json:
    """One GitHub Actions check run, as `statusCheckRollup` spells it."""
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion or "",
        "detailsUrl": "https://github.com/test/repo/actions/runs/1",
    }


def wire_pr(number: int, **overrides: object) -> Json:
    """One open PR of `test/repo`, with every field any command may ask for."""
    pr: Json = {
        "number": number,
        "title": f"Title of PR {number}",
        "url": f"https://github.com/test/repo/pull/{number}",
        "state": "OPEN",
        "headRefName": f"auto/branch-{number}",
        "headRefOid": f"{number:040x}",
        "author": {"login": "testuser", "is_bot": False},
        "isDraft": False,
        "isCrossRepository": False,
        "labels": [{"name": "ready"}],
        "statusCheckRollup": [],
        "comments": [],
        "reviews": [],
    }
    return pr | overrides


def read_wire[T](wire: GhWire, read: Callable[[RealGhClient], T]) -> T:
    """What the real adapter makes of what `wire` answers."""
    with pytest.MonkeyPatch.context() as patch:
        wire.install(patch)
        return read(RealGhClient())


def _asked(value: object, query: str) -> object:
    """`value` without the keys whose names are not words of `query`."""
    if isinstance(value, dict):
        return {
            key: _asked(item, query)
            for key, item in value.items()
            if re.search(rf"\b{key}\b", query)
        }
    if isinstance(value, list):
        return [_asked(item, query) for item in value]
    return value


@dataclass
class GhWire:
    login: str = "testuser"
    viewer_fails: bool = False
    prs: list[Json] = field(default_factory=list)
    issues: list[Json] = field(default_factory=list)
    # Review threads: of every PR, or per PR number.
    threads: list[Json] | dict[int, list[Json]] = field(default_factory=list)
    # GitHub's own verdict on a PR's checks, and whether it cut the list of them short.
    aggregate: str = "SUCCESS"
    checks_cut: bool = False
    check_runs: list[Json] = field(default_factory=list)
    inline: list[Json] = field(default_factory=list)
    # Sent as the whole GraphQL reply instead of the answer, when set.
    graphql_reply: Json | None = None
    argvs: list[list[str]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> GhWire:
        monkeypatch.setattr(RealGhClient, "_run", self.run)
        return self

    def run(self, argv: list[str], *, stdin: str | None = None) -> tuple[int, str, str]:
        self.argvs.append(argv)
        if argv[:3] == ["gh", "api", "user"]:
            if self.viewer_fails:
                return 1, "", "gh: Bad credentials (HTTP 401)"
            return 0, self.login + "\n", ""
        if argv[:3] == ["gh", "api", "graphql"]:
            query = next(a for a in argv if a.startswith("query="))
            # GitHub refuses a query that declares a variable and does not use it.
            for name in re.findall(r"\$(\w+):", query):
                if len(re.findall(rf"\${name}\b", query)) == 1:
                    error = (
                        f"Variable ${name} is declared by anonymous query but not used"
                    )
                    return 1, "", f"gh: {error}"
            return 0, json.dumps(self._graphql(query, argv)), ""
        if argv[:3] == ["gh", "pr", "list"]:
            limit = int(argv[argv.index("--limit") + 1])
            return 0, json.dumps([self._fields(p, argv) for p in self.prs[:limit]]), ""
        if argv[:3] == ["gh", "pr", "view"]:
            pr = next(p for p in self.prs if str(p["number"]) == argv[3])
            return 0, json.dumps(self._fields(pr, argv)), ""
        if argv[:2] == ["gh", "api"] and "check-runs" in argv[2]:
            size = re.search(r"per_page=(\d+)", argv[2])
            page = self.check_runs[: int(size[1]) if size else 30]
            reply = {"total_count": len(self.check_runs), "check_runs": page}
            return 0, json.dumps(reply), ""
        if argv[:2] == ["gh", "api"] and argv[-1].endswith("/comments"):
            return 0, json.dumps([self.inline]), ""
        raise AssertionError(f"GhWire cannot answer {argv}")

    def _fields(self, pr: Json, argv: list[str]) -> Json:
        wanted = argv[argv.index("--json") + 1].split(",")
        author = pr["author"]
        assert isinstance(author, dict)
        if author.get("is_bot"):
            # `gh` spells an app's login `app/<name>`, GraphQL just `<name>`.
            pr = pr | {"author": author | {"login": f"app/{author['login']}"}}
        return {name: pr[name] for name in wanted if name in pr}

    def _threads(self, argv: list[str]) -> list[Json]:
        if isinstance(self.threads, list):
            return self.threads
        number = next(a for a in argv if a.startswith("number="))
        return self.threads.get(int(number.removeprefix("number=")), [])

    def _page(self, threads: list[Json], query: str, argv: list[str]) -> Json:
        size = re.search(r"reviewThreads\(first: (\d+)", query)
        assert size
        after = [a.removeprefix("after=") for a in argv if a.startswith("after=")]
        start = int(after[0]) if after else 0
        end = start + int(size[1])
        page = {"hasNextPage": end < len(threads), "endCursor": str(end)}
        return {"pageInfo": page, "nodes": threads[start:end]}

    def _graphql(self, query: str, argv: list[str]) -> object:
        if self.graphql_reply is not None:
            return self.graphql_reply
        if "reviewThreads" in query:
            pull_request: Json = {
                "reviewThreads": self._page(self._threads(argv), query, argv),
                "reviews": {"nodes": []},
            }
            data: Json = {"repository": {"pullRequest": pull_request}}
        elif "pullRequests(" in query:
            nodes = [self._node(pr) for pr in self.prs]
            data = {"repository": {"pullRequests": {"nodes": nodes}}}
        elif "... on Issue" in query:
            data = {"search": {"nodes": self.issues}}
        else:
            raise AssertionError(f"GhWire cannot answer {query}")
        return {"data": _asked(data, query)}

    def _node(self, pr: Json) -> Json:
        """A PR as GraphQL spells it: labels and checks are connections."""
        author = pr["author"]
        assert isinstance(author, dict)
        return pr | {
            "author": {
                "__typename": "Bot" if author.get("is_bot") else "User",
                "login": author["login"],
            },
            "labels": {"nodes": pr["labels"]},
            "statusCheckRollup": {
                "state": self.aggregate,
                "contexts": {
                    "pageInfo": {"hasNextPage": self.checks_cut},
                    "nodes": pr["statusCheckRollup"],
                },
            },
        }
