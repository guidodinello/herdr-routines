---
id: "112"
title: "One answer to whether a job is due and how long it may run"
status: in-progress
priority: medium
area: scheduler
---

## Description

`schedule.decide` is a deep module, but every caller has to work out its inputs: which record is
the last scheduled run, when the job was first seen, whether an event replaces the cron. The tick,
the digest, `status` and `list` each do it on their own. How long a run may take is worked out per
kind in six places in `tick`, again in the digest, and again in `cli` for the systemd timeout.
Issue [108](108-digest-status-due-and-running.md) corrects today's wrong answers. This issue
removes the reason they happen.

## Design

A module that answers, for a job, its history and a time: is it due, missed, waiting or not
scheduled; when does it fire next; is a run of it live or stale; how long may a run take. It stays
pure: the clock and the history are passed in.

## Acceptance

- `tick`, `digest`, `status`, `list` and the systemd check of `validate` all ask this module.
- The run limit of each kind is written once.
- Behaviour does not change.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
