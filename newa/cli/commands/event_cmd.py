"""Event command for NEWA CLI."""

import copy
import logging
import sys
import urllib.parse
from collections import Counter
from typing import Optional

import click

try:
    from attrs import evolve
except ModuleNotFoundError:
    from attr import evolve

from newa import (
    EVENT_FILE_PREFIX,
    Arch,
    ArtifactJob,
    CLIContext,
    Compose,
    ErratumContentType,
    Event,
    EventType,
    JiraIssue,
    NVRParser,
    RoGTool,
    )
from newa.cli.initialization import initialize_et_connection
from newa.cli.utils import derive_compose, initialize_state_dir, test_file_presence
from newa.services.jira_connection import JiraConnection


def copy_events_from_previous_statedir(ctx: CLIContext) -> None:
    """Copy event files from the previous state directory to the current one."""
    if not ctx.new_state_dir:
        raise Exception("Do not use 'newa -P' or 'newa -D' together with 'event --prev-event'")
    if not ctx.prev_state_dirpath:
        raise Exception('Could not identify the previous state-dir')

    ctx_prev = copy.deepcopy(ctx)
    ctx_prev.state_dirpath = ctx.prev_state_dirpath

    artifact_jobs = list(ctx_prev.load_artifact_jobs(filter_events=True))
    if not artifact_jobs:
        raise Exception(f'No {EVENT_FILE_PREFIX} YAML files found in {ctx_prev.state_dirpath}')

    for artifact_job in artifact_jobs:
        ctx.save_artifact_job(artifact_job)


def load_event_ids_from_init_files(
        ctx: CLIContext) -> tuple[list[str], list[str], list[str], list[str]]:
    """
    Load event IDs from init files and return as tuple.

    Returns (errata_ids, compose_ids, rog_urls, jira_keys).
    """
    errata_ids: list[str] = []
    compose_ids: list[str] = []
    rog_urls: list[str] = []
    jira_keys: list[str] = []

    events = [e.event for e in ctx.load_initial_errata()]
    for event in events:
        if event.type_ is EventType.ERRATUM:
            errata_ids.append(event.id)
        if event.type_ is EventType.COMPOSE:
            compose_ids.append(event.id)
        if event.type_ is EventType.ROG:
            rog_urls.append(event.id)
        if event.type_ is EventType.JIRA:
            jira_keys.append(event.id)

    return errata_ids, compose_ids, rog_urls, jira_keys


def process_event_errata(
        ctx: CLIContext,
        errata_ids: list[str],
        compose_mapping: list[str],
        deduplicate_releases: bool) -> None:
    """Process erratum IDs and create corresponding artifact jobs."""
    if not errata_ids:
        return

    et = initialize_et_connection(ctx)

    for erratum_id in errata_ids:
        event = Event(type_=EventType.ERRATUM, id=erratum_id)
        errata = et.get_errata(event, logger=ctx.logger, deduplicate_releases=deduplicate_releases)

        for erratum in errata:
            release = erratum.release.strip()
            compose = derive_compose(release, compose_mapping, ctx.logger)

            # skip compose if it has been transformed to an empty compose
            if not compose:
                ctx.logger.info(
                    f"""Erratum release {release} transformed to an empty string, skipping""")
                continue

            ctx.logger.info(
                f"""Erratum release {release} transformed to a compose {compose}""")

            if erratum.content_type in (ErratumContentType.RPM, ErratumContentType.MODULE):
                artifact_job = ArtifactJob(
                    event=event,
                    erratum=erratum,
                    compose=Compose(id=compose),
                    rog=None)
                # Apply event filter if specified
                if ctx.should_filter_job(artifact_job):
                    continue
                ctx.save_artifact_job(artifact_job)

            # for docker content type we create ArtifactJob per build
            if erratum.content_type == ErratumContentType.DOCKER:
                erratum_clone = erratum.clone()
                for build in erratum.builds:
                    erratum_clone.builds = [build]
                    erratum_clone.components = [NVRParser(build).name]
                    artifact_job = ArtifactJob(
                        event=event,
                        erratum=erratum_clone,
                        compose=Compose(id=compose),
                        rog=None)
                    # Apply event filter if specified
                    if ctx.should_filter_job(artifact_job):
                        continue
                    ctx.save_artifact_job(artifact_job)


def process_event_composes(ctx: CLIContext, compose_ids: list[str]) -> None:
    """Process compose IDs and create corresponding artifact jobs."""
    for compose_id in compose_ids:
        event = Event(type_=EventType.COMPOSE, id=compose_id)
        artifact_job = ArtifactJob(
            event=event,
            erratum=None,
            compose=Compose(id=compose_id),
            rog=None)
        # Apply event filter if specified
        if ctx.should_filter_job(artifact_job):
            continue
        ctx.save_artifact_job(artifact_job)


# Maximum number of Jira issues used to determine the prevalent QA contact.
# A sample of this size is enough to tell the prevalent contact; it also
# keeps the lookup within a single page of Jira search results.
QA_CONTACT_MAX_ISSUES = 50


def get_prevalent_qa_contact(
        jira_connection: JiraConnection,
        jira_issues: list[str],
        logger: logging.Logger) -> Optional[str]:
    """Find the most frequent QA contact among given Jira issues.

    Fetches the "QA Contact" field of the given issues (at most
    QA_CONTACT_MAX_ISSUES of them) in a single Jira search and returns the
    email address of the contact set on the most of them. Ties are resolved
    in favor of the contact of the issue listed first in ``jira_issues``,
    independently of the order of Jira search results. Returns None when no
    issue has a QA contact with a visible email address. All failures are
    logged as warnings and result in None - the QA contact is an optional
    enhancement which must not abort event processing.
    """
    issues = jira_issues[:QA_CONTACT_MAX_ISSUES]
    if len(issues) < len(jira_issues):
        logger.debug(
            f'Using only the first {len(issues)} of {len(jira_issues)} Jira issues '
            'to determine the QA contact')
    # QA contact email of each issue, by issue key
    emails: dict[str, str] = {}
    # issues having a QA contact set, but without a visible email address
    # (e.g. hidden by user privacy settings on Jira Cloud)
    hidden: list[str] = []
    try:
        jira_connection.ensure_field_map_loaded()
        field = jira_connection.field_map.get('QA Contact')
        if not field or not field.id_:
            logger.warning(
                'Failed to find the "QA Contact" field in Jira, '
                'unable to determine the QA contact')
            return None
        result = jira_connection.search_issues_v3(
            f'key in ({", ".join(issues)})',
            fields=[field.id_], max_results=len(issues))
        for issue in result.get('issues') or []:
            if not isinstance(issue, dict):
                continue
            key = issue.get('key')
            fields = issue.get('fields')
            # the QA Contact field holds a user object or None
            contact = fields.get(field.id_) if isinstance(fields, dict) else None
            if not isinstance(key, str) or not isinstance(contact, dict):
                continue
            email = contact.get('emailAddress')
            if email and isinstance(email, str):
                emails[key] = email
            else:
                hidden.append(key)
    except Exception as error:
        logger.warning(
            f'Failed to fetch Jira issues {issues} ({error}), '
            'unable to determine the QA contact')
        return None
    if hidden:
        logger.warning(
            f'QA contact is set on Jira issues {hidden} but its email address is not '
            'visible to the configured Jira account, ignoring these issues')
    # count in the order of the given issues, Counter.most_common() keeps
    # contacts with equal counts in the order they were first counted
    counts = Counter(emails[key] for key in issues if key in emails)
    if not counts:
        logger.debug(f'No QA contact found on Jira issues {issues}')
        return None
    (qa_contact, count) = counts.most_common(1)[0]
    logger.debug(
        f'QA contact "{qa_contact}" is set on {count} of {len(issues)} Jira issues '
        'fixed by the merge request')
    return qa_contact


def process_event_rog_urls(
        ctx: CLIContext,
        rog_urls: list[str],
        compose_mapping: list[str]) -> None:
    """Process RoG merge request URLs and create corresponding artifact jobs."""
    if not rog_urls:
        return

    if not ctx.settings.rog_token:
        raise Exception('RoG token is not configured!')

    rog_tool = RoGTool(token=ctx.settings.rog_token)
    # created lazily, only when an MR references Jira issues and Jira
    # is configured
    jira_connection: Optional[JiraConnection] = None
    for url in rog_urls:
        mr = rog_tool.get_mr(url)
        if mr.jira_issues:
            if jira_connection is None:
                if ctx.settings.jira_url and ctx.settings.jira_token:
                    jira_connection = JiraConnection(
                        url=ctx.settings.jira_url,
                        token=ctx.settings.jira_token,
                        email=ctx.settings.jira_email if ctx.settings.jira_email else None)
                else:
                    ctx.logger.warning(
                        'Jira is not configured, unable to determine the QA contact '
                        'from the Jira issues fixed by the RoG merge request')
            if jira_connection is not None:
                mr = evolve(mr, qa_contact=get_prevalent_qa_contact(
                    jira_connection, mr.jira_issues, ctx.logger) or '')
        compose_id = derive_compose(mr.build_target, compose_mapping, ctx.logger)
        # skip MR if its build target has been transformed to an empty compose
        if not compose_id:
            ctx.logger.info(
                f'RoG build target {mr.build_target} transformed to an empty string, skipping')
            continue
        # narrow the built architectures to those supported for the compose
        # (e.g. i386 is valid only for RHEL-6), like it is done for errata
        archs = Arch.architectures(mr.archs, compose=compose_id)
        ctx.logger.info(
            f'RoG build target {mr.build_target} transformed to a compose {compose_id}, '
            f'built archs {[a.value for a in mr.archs]} narrowed to '
            f'{[a.value for a in archs]}')
        if not archs:
            ctx.logger.warning(
                f'RoG MR {url} has no architectures supported for compose {compose_id}, '
                f'it will not be scheduled unless --arch is used')
        mr = evolve(mr, archs=archs)
        event = Event(type_=EventType.ROG, id=url)
        artifact_job = ArtifactJob(
            event=event,
            erratum=None,
            compose=Compose(id=compose_id),
            rog=mr)
        # Apply event filter if specified
        if ctx.should_filter_job(artifact_job):
            continue
        ctx.save_artifact_job(artifact_job)


def process_event_jira_keys(ctx: CLIContext, jira_keys: list[str]) -> None:
    """Process Jira issue keys and create corresponding artifact jobs."""
    if not jira_keys:
        return

    # Initialize Jira connection
    if not ctx.settings.jira_url:
        raise Exception('Jira URL is not configured!')
    if not ctx.settings.jira_token:
        raise Exception('Jira token is not configured!')

    jira_conn = JiraConnection(
        url=ctx.settings.jira_url,
        token=ctx.settings.jira_token,
        email=ctx.settings.jira_email if ctx.settings.jira_email else None,
        )
    jira_connection = jira_conn.get_connection()

    for jira_key in jira_keys:
        event = Event(type_=EventType.JIRA, id=jira_key)

        # Fetch Jira issue details
        try:
            jira_issue_data = jira_connection.issue(jira_key)
            summary = jira_issue_data.fields.summary or ''

            # Get reporter and assignee names
            reporter = None
            if hasattr(jira_issue_data.fields, 'reporter') and jira_issue_data.fields.reporter:
                reporter = jira_issue_data.fields.reporter.displayName

            assignee = None
            if hasattr(jira_issue_data.fields, 'assignee') and jira_issue_data.fields.assignee:
                assignee = jira_issue_data.fields.assignee.displayName

            # Construct Jira issue URL
            jira_url = urllib.parse.urljoin(ctx.settings.jira_url, f'/browse/{jira_key}')

            jira_issue = JiraIssue(
                id=jira_key,
                summary=summary,
                url=jira_url,
                reporter=reporter,
                assignee=assignee,
                )
        except Exception as e:
            ctx.logger.warning(f'Failed to fetch Jira issue {jira_key}: {e}')
            # Create minimal JiraIssue with just the key and URL
            jira_url = urllib.parse.urljoin(ctx.settings.jira_url, f'/browse/{jira_key}')
            jira_issue = JiraIssue(
                id=jira_key,
                summary='',
                url=jira_url,
                reporter=None,
                assignee=None,
                )

        artifact_job = ArtifactJob(
            event=event,
            erratum=None,
            compose=None,
            rog=None,
            jira_issue=jira_issue)
        # Apply event filter if specified
        if ctx.should_filter_job(artifact_job):
            continue
        ctx.save_artifact_job(artifact_job)


@click.command(name='event')
@click.option(
    '-e', '--erratum', 'errata_ids',
    default=[],
    multiple=True,
    help='Specifies erratum-type event for a given advisory ID.',
    )
@click.option(
    '-c', '--compose', 'compose_ids',
    default=[],
    multiple=True,
    help='Specifies compose-type event for a given compose.',
    )
@click.option(
    '--jira-issue', 'jira_keys',
    default=[],
    multiple=True,
    help='Specifies Jira event for a given issue key.',
    )
@click.option(
    '--rog-mr', 'rog_urls',
    default=[],
    multiple=True,
    help='Specifies RoG merge-request URL.',
    )
@click.option(
    '--compose-mapping', 'compose_mapping',
    default=[],
    multiple=True,
    help=('Custom Erratum release to Testing Farm compose mapping in the form '
          '"RELEASE=COMPOSE". For example, '
          '"--compose-mapping RHEL-9.4.0.Z.MAIN+EUS=RHEL-9.4.0-Nightly". '
          'Can be specified multiple times, the 1st match is used'
          ),
    )
@click.option(
    '--deduplicate-releases',
    is_flag=True,
    default=None,
    help='Deduplicate erratum releases that map to the same Testing Farm compose',
    )
@click.option(
    '--prev-event',
    is_flag=True,
    default=False,
    help='Copy events from the previous NEWA state-dir',
    )
@click.pass_obj
def cmd_event(
        ctx: CLIContext,
        errata_ids: list[str],
        compose_ids: list[str],
        jira_keys: list[str],
        rog_urls: list[str],
        compose_mapping: list[str],
        deduplicate_releases: Optional[bool],
        prev_event: bool) -> None:
    """Process events and create artifact jobs."""
    ctx.enter_command('event')

    # ensure state dir is present and initialized
    initialize_state_dir(ctx)

    if ctx.settings.newa_clear_on_subcommand:
        ctx.remove_job_files(EVENT_FILE_PREFIX)

    if test_file_presence(ctx.state_dirpath, EVENT_FILE_PREFIX) and not ctx.force:
        ctx.logger.error(
            f'"{EVENT_FILE_PREFIX}" files already exist in state-dir {ctx.state_dirpath}, '
            'use --force to override')
        sys.exit(1)

    # copy events from the previous statedir
    if prev_event:
        copy_events_from_previous_statedir(ctx)

    # Load event IDs from init files if not provided via command line
    if not errata_ids and not compose_ids and not rog_urls and not jira_keys:
        errata_ids, compose_ids, rog_urls, jira_keys = load_event_ids_from_init_files(ctx)

    # Validate that at least one event source is provided
    if not errata_ids and not compose_ids and not rog_urls and not jira_keys and not prev_event:
        raise Exception('Missing event IDs!')

    # Determine deduplicate_releases setting: CLI option overrides config file
    deduplicate = (deduplicate_releases
                   if deduplicate_releases is not None
                   else ctx.settings.et_deduplicate_releases)

    # Process different event types
    process_event_errata(ctx, errata_ids, compose_mapping, deduplicate)
    process_event_composes(ctx, compose_ids)
    process_event_rog_urls(ctx, rog_urls, compose_mapping)
    process_event_jira_keys(ctx, jira_keys)
