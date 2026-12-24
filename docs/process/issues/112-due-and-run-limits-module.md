---
id: "112"
title: "One answer to whether a job is due and how long it may run"
status: done
priority: medium
area: scheduler
---

## Description

`schedule.decide` is a deep module, but every caller has to work out its inputs: which record is
the last scheduled run, when the job was first seen, whether an event replaces the cron. The tick,
the digest, `status` and `scheduled` each do it on their own. How long a run may take is worked out per
kind in six places in `tick`, again in the digest, and again in `cli` for the systemd timeout.
Issue [108](108-digest-status-due-and-running.md) corrects today's wrong answers. This issue
removes the reason they happen.

## Design

A module that answers, for a job, its history and a time: is it due, missed, waiting or not
scheduled; when does it fire next; is a run of it live or stale; how long may a run take. It stays
pure: the clock and the history are passed in.

## Acceptance

- `tick`, `digest`, `status`, `scheduled` and the systemd check of `validate` all ask this module.
- The run limit of each kind is written once.
- Behaviour does not change.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: done. `schedule.py` answers due / missed / not due / not scheduled, next fire,
  open run, stale, run limit and tick budget from a job, its records and a time. A pending retry
  stays in `retry.py`, which takes `decide`'s answer. Deliberate changes to behaviour, all on a run
  that writes a row per PR, target or event: it stays open until its own ending (`status` says
  `running`, the digest does not call it missed, a tick skips it); killed after its first row, it
  blocks its job until the limit plus margin and then gets `interrupted_unknown`; an old one left
  that way is closed once by the first tick; a raise gets one `failed` row with the `run_id` and
  trigger, from a person's `run` or `/job` too, which also sends one message; and a PR gate's limit
  is `timeout_ms` times `max_workers_per_tick`, so a killed one blocks its job for longer. A manual
  audit run now gets the audit limit (no effect today: manual runs skip that check). Also `status`
  says `not due` for a disabled job, not `missed` or `due now`.
