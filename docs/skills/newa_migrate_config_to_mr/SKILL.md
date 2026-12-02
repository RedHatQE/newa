---
name: newa_migrate_config_to_mr
description: Migrate NEWA issue-config and recipe YAML files from errata-only testing to dual-event (erratum + RoG MR) testing, following the NEWA RoG MR testing presentation
---

# Migrate NEWA config from errata to RoG MR testing

Migrate a project's NEWA configuration so the same setup accepts both
`newa event --erratum <ID>` and `newa event --rog-mr <MR URL>`. RoG
(RHEL on GitLab) MR builds exist much earlier than advisories — every MR
can produce Brew/Konflux builds via its `build_rpm` pipeline job — and
NEWA treats the MR as just another event type feeding the same pipeline
(Jira, Testing Farm, ReportPortal).

Two file kinds are touched: **issue-config** (`NEWA/issue-config/*.yaml`)
and **recipe** (`NEWA/recipe/*.yaml`). Everything downstream is
event-type agnostic and needs no changes.

## Event data mapping

When porting templates, use this erratum ⇄ RoG equivalence:

| erratum event            | RoG MR event                          |
|--------------------------|---------------------------------------|
| `ERRATUM.id`             | `ROG.mr_number` / `ROG.id`            |
| `ERRATUM.builds` (NVRs)  | `ROG.builds`                          |
| — (not needed)           | `ROG.build_task_id` (brew task)       |
| `ERRATUM.release`        | `ROG.build_target` (e.g. `rhel-9.5.0-candidate`) |
| `ERRATUM.components` / `archs` | `ROG.components` / `ROG.archs` |
| `erratum_comment_triggers` | `rog_comment_triggers` (MR notes)  |

Notes:
- The compose is derived from `ROG.build_target` via the same
  `--compose-mapping` used for errata releases.
- The `newa_id` includes the build task ID — a new push to the MR
  re-triggers respins of the Jira task, like a new erratum spin does.
- A GitLab token is required (`[rog] token` in newa config or
  `NEWA_ROG_TOKEN` env var). No Errata Tool connection needed for RoG
  runs.

## Procedure

1. **Locate the config**: find the project's issue-config and recipe
   files (typically `NEWA/issue-config/` and `NEWA/recipe/` in the
   tests repo). Read them fully before editing.
2. **Migrate the issue-config** (see "Issue-config" below).
3. **Migrate each recipe** (see "Recipe file" below).
4. **Verify** (see "Verification" below).

## Issue-config migration

### Must

- **Split `ERRATUM.*`-templated summaries/descriptions per event type.**
  Preferred approach: create a dedicated `mr.yaml` next to the existing
  `errata.yaml`, templated on `ROG.*` (keep the errata file untouched).
  If instead a single file is kept, every summary/description/default
  that references `ERRATUM.*` needs a per-event split.
- **Update `job_recipe:` URLs after recipe renames** — if recipes are
  renamed from `errata-*.yaml` to `*.yaml` during migration, fix all
  `job_recipe:` references in the issue-config.
- Rename the epic id (e.g. `errata_epic` → `mr_epic`) and switch
  comment triggers from `erratum_comment_triggers` to
  `rog_comment_triggers` in the MR variant.

### Recommended

- **Include the MR workflow checklist** — the ready-made MR twin of the
  errata workflow checklist. One include line in `mr.yaml`:

  ```yaml
  include:
    - https://gitlab.cee.redhat.com/baseos-qe/newa/-/raw/main/BASEQESEC-other/issue-config/mr-workflow-checklist.yaml
  ```

  This creates a `mrw_checklist` task (plus subtask issues: specfile,
  patches, docs, cut, update, verification, …) under `mr_epic`,
  templated on `ROG.*`.

### Worked example (opencryptoki)

`errata.yaml` (before) and `mr.yaml` (after) — same structure, ROG
variables:

```yaml
# mr.yaml
include:
 - https://gitlab.cee.redhat.com/baseos-qe/newa/-/raw/main/BASEQESEC-other/issue-config/jira-project-config.yaml
 - https://gitlab.cee.redhat.com/baseos-qe/newa/-/raw/main/BASEQESEC-other/issue-config/mr-workflow-checklist.yaml

issues:
 - summary: "opencryptoki MR#{{ ROG.mr_number }} {{ ROG.build_target }} testing"
   description: "{{ ROG.id }}\n{{ ROG.components|join(' ') }}"
   type: epic
   id: mr_epic
   on_respin: keep
   rog_comment_triggers:
     - jira

 - summary: "MR#{{ ROG.mr_number }} Sanity and regression testing {{ ROG.builds|join(' ') }}"
   description: "Run all automated tests"
   type: task
   id: task_regression
   parent_id: mr_epic
   on_respin: close
   job_recipe: https://gitlab.cee.redhat.com/rhel-tests/opencryptoki/-/raw/main/NEWA/recipe/regression.yaml
   auto_transition: True
```

Keep the same task ids (`task_regression`, …) across both files so
tooling/filters keep working. `defaults:` like
`assignee: '{{ ERRATUM.people_assigned_to }}'` are erratum-specific —
drop or replace them in the MR variant (RoG has no assignee
equivalent).

## Recipe file migration

The core idea: **`fixtures:` keep only event-agnostic settings; every
erratum- or MR-specific definition moves into its own branch of the
`event` dimension.** A definition is event-specific if it references
`ERRATUM.*` or `ROG.*`, or only makes sense for one event type.
Everything else — tmt url/ref, plans, composes, arch filtering, RP
launch names — stays shared.

### Must

1. **One branch per event type.**

   ```yaml
   fixtures:                    # event-type agnostic only
     tmt:
       url: https://gitlab.cee.redhat.com/rhel-tests/opencryptoki.git
       ref: main
     context:
       distro: "{{ COMPOSE.id }}"
   dimensions:
     event:
       - when: EVENT is erratum  # ERRATUM.*, context.erratum, …
         …
       - when: EVENT is RoG      # ROG.*, build task ID, …
         …
   ```

   Move erratum-specific definitions (the `context.erratum` key,
   `ERRATUM.*` templates, …) into the erratum branch; create a new
   `when: EVENT is RoG` branch for MR-specific settings.

2. **Update artifact installation.** Each event branch installs its own
   artifact:

   ```yaml
   dimensions:
     event:
       # erratum — install the NVRs from the advisory
       - when: EVENT is erratum
         testingfarm:
           cli_args: "--redhat-brew-build {{ ERRATUM.builds|join(' --redhat-brew-build ') }}"
       # RoG MR — install the brew task of the MR build
       - when: EVENT is RoG
         testingfarm:
           cli_args: "--redhat-brew-build {{ ROG.build_task_id }}"
   ```

   Testing Farm installs the builds itself, so the tests stay
   event-agnostic. Alternative (used by opencryptoki): pass env vars
   (`BUILDS: "{{ ERRATUM.builds|join(' ') }}"` for errata,
   `TASKS: "{{ ROG.build_task_id }}"` for RoG) and let the tests set up
   the brew repo themselves.

3. **Re-split every `when:` that reads `ERRATUM.*`.** Anything branching
   on `ERRATUM.release` needs a RoG counterpart keyed on the build
   target — one dimension entry per event type. Z-stream detection:

   ```yaml
   # erratum
   - when: 'EVENT is erratum and ERRATUM.release is match("RHEL-.*[.]Z.*")'
   # RoG
   - when: 'EVENT is RoG and ROG.build_target is match(".*-z.*")'
   ```

   Same pattern for anything else release-specific — e.g. skipping EP11
   plans on RHEL-8 needs one entry per event type
   (`ERRATUM.release is not match("RHEL-8.*")` ⇄
   `ROG.build_target is not match("rhel-8.*")`).

### Nice to have (not required)

- **Neutral `BUILD_DESCRIPTION` env var** so shared fixtures (e.g.
  `launch_description: "Package update to {{ ENVIRONMENT.BUILD_DESCRIPTION }}"`)
  read well for both event types:

  ```yaml
  dimensions:
     event:
       - when: EVENT is erratum
         environment:
           BUILD_DESCRIPTION: "{{ ERRATUM.builds|join(' ') }} from ER#{{ ERRATUM.id }}"
       - when: EVENT is RoG
         environment:
           BUILD_DESCRIPTION: "{{ ROG.builds|join(' ') }} from MR !{{ ROG.mr_number }}"
  ```

- MR comments: `rog_comment_triggers: [jira]` on the epic with
  `[rog] enable_comments = 1` in the newa config (add `execute` and
  `report` triggers to comment at those stages too).
- Per-event test finetuning (e.g. arch restriction in the RoG branch).
- Pretty ReportPortal descriptions for both event types.

## Verification

After migrating, trigger a manual RoG run (there is no automated
Jenkins job for MR testing yet):

```
newa event --rog-mr <MR URL> jira --issue-config NEWA/issue-config/mr.yaml schedule execute report
```

- Prerequisite: GitLab token in `[rog] token` (newa config) or
  `NEWA_ROG_TOKEN`.
- Use the same chained pipeline as errata; add `--no-wait` on
  `execute` for non-interactive runs.
- Helpers work as usual: `newa search --rog-mr PATTERN`,
  `newa list --refresh`, `newa cancel`.
- Re-run on a new push: same command — NEWA respins the Jira task.
- Confirm the errata path still works with the original
  `--erratum` command; the goal is one configuration accepting both
  event types.

## References

- Worked dual-event example: `opencryptoki/NEWA/` in the tests repo
  (`issue-config/{errata,mr}.yaml`, `recipe/{regression,package_update,image-mode}.yaml`).
- Generic dual-event config: `GENERAL/` in the shared NEWA config repo
  (gitlab.cee.redhat.com/baseos-qe/newa).
- MR workflow checklist: `BASEQESEC-other/issue-config/mr-workflow-checklist.yaml`
  and its recipe `BASEQESEC-other/recipe/mrw_checklist.yaml` in the
  shared NEWA repo.
- NEWA docs: https://gitlab.cee.redhat.com/baseos-qe/newa
