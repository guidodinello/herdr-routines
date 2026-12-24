"""A stand-in for the `gh` binary, under the real `RealGhClient`.

It holds what GitHub knows and answers each command with **only the fields that command
asked for** (the `--json` list, or the selection sets of the GraphQL query). A fake that
returns a field nobody asked for hides the bug of not asking for it.
"""

import itertools
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest

from herdr_routines.github import RealGhClient

Json = dict[str, object]
# name, or "... Type" for a fragment -> what it selects in turn
Selection = dict[str, "Selection"]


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


def wire_issue(number: int, *labels: str) -> Json:
    """One open issue of `test/repo`, opened by the viewer."""
    return {
        "number": number,
        "title": f"Issue {number}",
        "author": {"__typename": "User", "login": "testuser"},
        "labels": {"nodes": [{"name": name} for name in labels]},
    }


def newest_issues(*numbers: int) -> list[Json]:
    """Open issues in the order the search answers them."""
    return [wire_issue(n) for n in sorted(numbers, reverse=True)]


def read_wire[T](wire: GhWire, read: Callable[[RealGhClient], T]) -> T:
    """What the real adapter makes of what `wire` answers."""
    with pytest.MonkeyPatch.context() as patch:
        wire.install(patch)
        return read(RealGhClient())


def _selection(tokens: Iterator[str]) -> Selection:
    """The selection set whose `{` was just read. Arguments are skipped, and an aliased
    field goes by its alias, as in the reply."""
    fields: Selection = {}
    last = ""
    for token in tokens:
        if token == "}":
            break
        if token == "{":
            fields[last] = _selection(tokens)
        elif token == "(":
            depth = 1
            while depth:
                inner = next(tokens)
                depth += (inner == "(") - (inner == ")")
        elif token == ":":
            next(tokens)
        elif token == "...":
            next(tokens)  # "on"
            last = f"... {next(tokens)}"
            fields[last] = {}
        else:
            last = token
            fields[last] = {}
    return fields


def _selects_on_a_union(selection: Selection) -> bool:
    """A plain field beside fragments, which GitHub refuses on a union."""
    plain = {name for name in selection if not name.startswith("... ")}
    mixed = len(plain) < len(selection) and bool(plain - {"__typename"})
    return mixed or any(map(_selects_on_a_union, selection.values()))


def _asked(value: object, selection: Selection) -> object:
    """`value` with only the keys `selection` asks for at that place."""
    if isinstance(value, list):
        return [_asked(item, selection) for item in value]
    if not isinstance(value, dict):
        return value
    fields: Selection = {}
    for name, inner in selection.items():
        if not name.startswith("... "):
            fields[name] = inner
        elif value.get("__typename") in (None, name.removeprefix("... ")):
            fields |= inner
    return {k: _asked(v, fields[k]) for k, v in value.items() if k in fields}


@dataclass(slots=True)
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
            tokens = re.findall(r"\.\.\.|\w+|[{}():]", query.split("{", 1)[1])
            selection = _selection(iter(tokens))
            if _selects_on_a_union(selection):
                return 1, "", "gh: Selections can't be made directly on unions"
            # `-F` types a value by its looks, and GitHub refuses that for a String.
            for flag, argument in itertools.pairwise(argv):
                name, _, value = argument.partition("=")
                typed = value in ("true", "false", "null") or value.isdigit()
                if flag == "-F" and typed and re.search(rf"\${name}: String", query):
                    return 1, "", f"gh: Variable ${name} was provided invalid value"
            return 0, json.dumps(self._graphql(query, selection, argv)), ""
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
        return {name: pr[name] for name in wanted if name in pr}

    def _threads(self, argv: list[str]) -> list[Json]:
        if isinstance(self.threads, list):
            return self.threads
        number = next(a for a in argv if a.startswith("number="))
        return self.threads.get(int(number.removeprefix("number=")), [])

    def _page(self, name: str, items: list[Json], query: str, argv: list[str]) -> Json:
        """One page of the connection `name`, of the size the query asks for."""
        size = re.search(rf"{name}\([^)]*first: (\d+)", query)
        assert size
        after = [a.removeprefix("after=") for a in argv if a.startswith("after=")]
        start = int(after[0]) if after else 0
        end = start + int(size[1])
        page = {"hasNextPage": end < len(items), "endCursor": str(end)}
        return {"pageInfo": page, "nodes": items[start:end]}

    def _graphql(self, query: str, selection: Selection, argv: list[str]) -> object:
        if self.graphql_reply is not None:
            return self.graphql_reply
        if "reviewThreads" in query:
            pull_request: Json = {
                "reviewThreads": self._page(
                    "reviewThreads", self._threads(argv), query, argv
                ),
                "reviews": {"nodes": []},
            }
            data: Json = {"repository": {"pullRequest": pull_request}}
        elif "pullRequests(" in query:
            nodes = [self._node(pr) for pr in self.prs]
            data = {"repository": {"pullRequests": {"nodes": nodes}}}
        elif "timelineItems(" in query:
            activity: Json = {"comments": {"nodes": []}, "timelineItems": {"nodes": []}}
            data = {"repository": {"issue": activity}}
        elif "issues(states: OPEN" in query:
            issues = self._page("issues", self.issues, query, argv)
            data = {"repository": {"issues": issues}}
        else:
            raise AssertionError(f"GhWire cannot answer {query}")
        return {"data": _asked(data, selection)}

    def _node(self, pr: Json) -> Json:
        """A PR as GraphQL spells it: labels and checks are connections."""
        author = pr["author"]
        assert isinstance(author, dict)
        return pr | {
            "author": {
                "__typename": "Bot" if author.get("is_bot") else "User",
                # `gh` spells an app's login `app/<name>`, GraphQL just `<name>`.
                **{
                    k: v.removeprefix("app/") for k, v in author.items() if k == "login"
                },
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
