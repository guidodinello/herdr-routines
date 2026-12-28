---
id: "149"
title: "A cron with `R` is drawn again at every read"
status: blocked
priority: low
area: config
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

croniter reads `R` as a random value and draws it each time the cron is read. `R R * * *` passes `validate`,
but every tick sees another time of day, so the job runs at no set time, more than once a day or not at all.
`0 0 R 2 *` can pass one `validate` and fail the next, and a failure there rolls a deploy back.

## Design

`validate` reports a cron with `R` as an error that names the job. As in issue
[135](135-cron-that-never-fires-breaks-status.md), not the loader: one refused file stops the whole tick. `H`
is not affected: croniter does not read it without a key, so it is an error today.

## Acceptance

- `validate` exits 1 for `R R * * *` and for `R(0-30) 3 * * *`, and names the job and the cron.
- Names such as `FRI` and `MAR` are still accepted.

## Log

- **2026-12-28**: found by the planner of issue 135. Four reads of `R R * * *` gave four different times.
