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
| `ERRATUM.builds` (NVRs)  | `ROG.builds` (display only, see below) |
| — (not needed)           | `ROG.build_task_id` (brew task, install this) |
| `ERRATUM.release`        | `ROG.build_target` (e.g. `rhel-9.5.0-candidate`) |
| `ERRATUM.components` / `archs` | `ROG.components` / `ROG.archs` |
| `ERRATUM.jira_issues`    | `ROG.jira_issues` (`RHEL-*` keys from `Resolves:` lines) |
| `erratum_comment_triggers` | `rog_comment_triggers` (MR notes)  |

Notes:
- `ROG.builds` is not an installable NVR. When draft builds are
  enabled (the default), it is the draft build name
  (`foo-1.0-1.el7,draft_4175632`) for both Brew- and Konflux-built
  MRs; once the MR is merged and the build is promoted, the `,draft_N`
  suffix is dropped. When draft builds are disabled
  (`feature::draft-builds::disabled` label), it is the regular build
  name. Use `ROG.builds` in summaries and descriptions, and install by
  `ROG.build_task_id`.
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
  that references `ERRATUM.*` needs a per-event split:
  - add `when: EVENT is erratum` to every existing erratum issue (AND it
    into an existing `when:`, e.g.
    `'EVENT is erratum and ERRATUM.release is match(...)'`), and
    `when: EVENT is RoG` to every MR issue;
  - move `ERRATUM.*` templates out of `defaults:` (typically
    `assignee: '{{ ERRATUM.people_assigned_to }}'`) into the erratum
    issues. Defaults apply to every issue, and `ERRATUM` is `None` for a
    RoG event.
- **Port `links:`.** An erratum issue usually links the advisory's bugs
  (`"is related to": "{{ ERRATUM.jira_issues }}"`). Give the MR issue
  the RoG equivalent, otherwise MR test tasks are not linked to the bug
  being fixed:

  ```yaml
  links:
    "is related to": "{{ ROG.jira_issues | default([]) }}"
  ```

  `ROG.jira_issues` is parsed from `Resolves:` trailer lines in the MR
  description and commit messages, and only `RHEL-<number>` keys are
  picked up. An MR that references its bug any other way gets no links.

  `default([])` keeps the config working with newa versions that predate
  `ROG.jira_issues`. Without it, the undefined value renders as a link to
  an issue named `None`.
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

   If the recipe keeps `fixtures:` event-agnostic and passes builds
   through an env var, use a dedicated variable for what Testing Farm
   installs (NVRs for errata, the task ID for RoG) instead of reusing a
   display variable fed from `ROG.builds`:

   ```yaml
   fixtures:
     testingfarm:
       cli_args: "{% if ENVIRONMENT.BREW_ARTIFACTS %}--redhat-brew-build {{ ENVIRONMENT.BREW_ARTIFACTS.split() | join(' --redhat-brew-build ') }}{% endif %}"
   adjustments:
     - when: EVENT is erratum
       environment:
         BUILDS: "{{ ERRATUM.builds | join(' ') }}"
         BREW_ARTIFACTS: "{{ ERRATUM.builds | join(' ') }}"
     - when: EVENT is RoG
       environment:
         BUILDS: "{{ ROG.builds | join(' ') }}"
         BREW_ARTIFACTS: "{{ ROG.build_task_id }}"
   ```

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

   For rules that only depend on the RHEL version, the event's compose
   is a simpler alternative. It is set for both event types (the RoG
   build target is mapped to a compose at the `event` step), so one rule
   covers both events:
   - in a recipe `when:`, use `ORIGINAL.COMPOSE.id`, e.g.
     `ORIGINAL.COMPOSE.id is not match("RHEL-8.*")`. There `COMPOSE` is
     the combination's own compose, which is a raw template (or another
     value) when the combination sets `compose:`;
   - in an issue-config `when:`, `COMPOSE.id` is the event's compose.

   Keep the per-event split where the compose doesn't carry the
   information, such as z-stream detection.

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

## Image mode

Image-mode recipes need the same treatment as package-mode ones: keep
`fixtures:` event-agnostic and move `ERRATUM.*` / `ROG.*` into the event
branches. Settings derived from `COMPOSE.id` (bootc base image, an
image-mode compose name) already work for both events. If such a
recipe overrides `compose:`, use `ORIGINAL.COMPOSE.id` in its `when:`
conditions (see above). If image mode
should only run for some releases, gate the MR image-mode issue with its
own `when:` instead of copying the erratum one.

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
- Don't use `execute --continue` for the first execute of a run. It is
  meant for resuming, so it skips the "initiated" Jira comment, the
  initiated transition and the MR note. `--restart-request` and
  `--restart-result` behave the same way.
- The MR must have a `build_rpm` job in its pipeline. MRs without one
  (e.g. changes that didn't trigger a build) fail at the `event` step
  and can't be used as a trial.
- Check the rendered `schedule-*.yaml`: for a RoG event, `cli_args`
  must have `--redhat-brew-build <task ID>`, not an NVR.
- If the config covers both Brew-built and Konflux-built targets (e.g.
  RHEL-7 MRs still build in Brew), run a trial on each. newa reads the
  two build types differently, and a Konflux trial doesn't show
  Brew-only problems.

## References

- Worked dual-event example: `opencryptoki/NEWA/` in the tests repo
  (`issue-config/{errata,mr}.yaml`, `recipe/{regression,package_update,image-mode}.yaml`).
- Generic dual-event config: `GENERAL/` in the shared NEWA config repo
  (gitlab.cee.redhat.com/baseos-qe/newa).
- MR workflow checklist: `BASEQESEC-other/issue-config/mr-workflow-checklist.yaml`
  and its recipe `BASEQESEC-other/recipe/mrw_checklist.yaml` in the
  shared NEWA repo.
- NEWA docs: https://gitlab.cee.redhat.com/baseos-qe/newa
