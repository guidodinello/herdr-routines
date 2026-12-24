---
id: "114"
title: "Job types apart from the config parser, and `validate` rules out of the CLI"
status: done
priority: low
area: config
---

## Description

`config.py` has 2,300 lines. 25 modules import it, and all but one only need its types, so a reader
looking for `Job` goes through the YAML parser first. Adding one job key takes six edits in the
file.

The rules of `validate` are private functions of the CLI. Tests call them directly 45 times
(`_cmd_validate` 22, `_check_systemd_timeout` 23), because there is no other way in.

## Design

`config` keeps the job types, and the parser moves to a module of its own. A job key is declared
once, with its type, its default and the kinds that accept it. The rules of `validate` become a
module that takes a loaded config and returns findings, which the CLI prints.

## Acceptance

- Importing the job types does not load the YAML parser.
- Adding a job key means one declaration and its use. Parsing, defaults and "not supported for this
  kind" errors come from the declaration.
- Tests of the `validate` rules call the module's interface, not private functions of the CLI.
- The output and exit code of `validate` do not change for the shipped job files.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: first of two PRs, the moves, with no behaviour change. The job types stay in
  `config.py`, the loader is `config_file.py`, and the rules of `validate` are
  `validate.check_config`, which returns `ConfigFinding`s. Still to do: declare each job key once,
  as metadata on its `Job` field.
- **2026-12-24**: second of two PRs. Each job key is declared once, as `JobKey` metadata on its
  `Job` field, and the loader reads parsing, defaults and refusals from it. `validate` warns about a
  key the job's kind does not read, and about a systemd unit that misses a PR gate's later agent
  starts. `failure_markers: []` now turns the quota scan off for a pipeline too. The shipped
  `feature-pipeline` job no longer sets `start_timeout_ms`, `agent_kind` or `model`, which
  nothing reads for a pipeline.
