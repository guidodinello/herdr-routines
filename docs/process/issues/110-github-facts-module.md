---
id: "110"
title: "One module for facts read from GitHub"
status: in-progress
priority: medium
area: runner
---

## Description

`GhClient` has 13 methods, and 6 of them return raw JSON, so its callers have to know GitHub's
field names and shapes. Checks, review threads, comments, authors and PR state are parsed in
`auto_fix`, `gates`, `pipeline_run`, `verify`, `gc`, `pick_feature` and `issue_refinement`, each
with its own rules. Issue [106](106-failed-actions-checks-unseen.md) comes from two readers of the
same check. `enrich_event_detail` reads a `title` that its query never asks for.

`auto_fix` has 1,900 lines, and 18 modules import it, most of them only for these readers. It is
also part of the one import cycle in the package: `auto_fix`, `config`, `history`, `repos`.

## Design

A module whose interface returns typed facts (a PR, its checks, its review threads, their authors)
and hides queries, paging, field names and the two check shapes. `gh` stays the one real adapter
behind the seam, with a fake for tests. The rule for which authors are trusted lives here, once.

## Acceptance

- No module outside it reads a raw GitHub payload.
- One definition each for: a check's outcome, an unresolved thread, a reply, a trusted author, and
  a PR that belongs to this repository.
- The import cycle is gone, or the log below says why it stays.
- An event's title is really read from GitHub, or no longer looked for.
- Behaviour does not change otherwise.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: first of three PRs. The `gh` client, its types and the readers of logins,
  labels, checks and search results moved unchanged to the leaf module `github.py`, and the
  review prompt to the leaf `review_prompt.py`. The import cycle is gone: `config` imports
  neither `auto_fix` nor `repos`, and `tests/test_import_graph.py` keeps it that way. The
  readers still return raw JSON.
