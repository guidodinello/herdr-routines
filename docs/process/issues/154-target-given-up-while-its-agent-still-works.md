---
id: "154"
title: "A PR or review can be given up while its agent is still working"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

An agent can outlive the tick that started it. The check for a live agent comes after the one for attempts, so a
target whose last worker was killed with the tick is given up at once, even if that agent is still at work. The
message can then say "rescue or discard by hand" about a tree the agent is still editing, or "given up" about a
review that is posted a minute later. Edits that begin after the message are told to nobody.

## Design

A spent target whose agent is live is passed over without a message, and looked at again on the next run. Build
it after issue [147](147-live-worker-checks-match-too-much-and-too-little.md), which settles what "live" means.

## Acceptance

- Through the tick, budget 1: the tick is killed and the agent still works. No message until it stops, then one.
- The same for a review.

## Log

- **2026-12-28**: found by the coder of issue 128. Read from the code, not reproduced.
