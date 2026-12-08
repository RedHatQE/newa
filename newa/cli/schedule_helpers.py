"""Helper functions for the Schedule command."""

import os
import re
import sys
from typing import Any, Optional

from newa import (
    Arch,
    CLIContext,
    JiraJob,
    RawRecipeConfigDimension,
    RawRecipeReportPortalConfigDimension,
    RawRecipeTFConfigDimension,
    RecipeConfig,
    ReportPortalError,
    Request,
    get_url_basename,
    render_template,
    short_sleep,
    yaml_parser,
    )
from newa.cli.constants import JIRA_NONE_ID
from newa.cli.jira_helpers import jira_fields_to_template_vars


def _determine_architectures(
        ctx: CLIContext,
        arch_options: list[str],
        jira_job: JiraJob,
        compose: Optional[str]) -> list[Arch]:
    """Determine which architectures to use for scheduling."""
    includes, excludes = Arch.parse_filters(arch_options)

    if includes:
        architectures = Arch.architectures(includes, compose=compose)
    # When the artifact carries architecture metadata, honor it verbatim - even
    # when it is empty. An empty list is not missing metadata; it means the
    # artifact targets only unsupported architectures (e.g. riscv64) and so must
    # not fall back to the defaults below.
    elif jira_job.erratum:
        architectures = jira_job.erratum.archs
    elif jira_job.rog:
        architectures = jira_job.rog.archs
    else:
        architectures = Arch.architectures(compose=compose)

    # Drop any explicitly excluded architectures (--arch !<arch>)
    if excludes:
        architectures = [a for a in architectures if a not in excludes]

    return architectures


def _prepare_initial_config(
        ctx: CLIContext,
        jira_job: JiraJob,
        compose: Optional[str]) -> RawRecipeConfigDimension:
    """Prepare initial configuration from jira_job."""
    # Recipe should never be None here (checked in _process_jira_job)
    assert jira_job.recipe is not None, "Recipe must not be None"

    initial_config = RawRecipeConfigDimension(
        compose=compose,
        environment=jira_job.recipe.environment or {},
        context=jira_job.recipe.context or {})

    # Add erratum context if testing erratum
    if jira_job.erratum:
        initial_config['context'].update({'erratum': str(jira_job.erratum.id)})

    ctx.logger.debug(f'Initial config: {initial_config})')
    return initial_config


def _process_fixtures(
        ctx: CLIContext,
        fixtures: list[str],
        cli_config: RawRecipeConfigDimension) -> None:
    """Process command-line fixtures and update cli_config in place."""
    if not fixtures:
        return

    for fixture in fixtures:
        r = re.fullmatch(r'([^\s=]+)=(.*)', fixture)
        if not r:
            raise Exception(
                f"Fixture {fixture} does not have expected format 'name=value'")

        fixture_name, fixture_value = r.groups()
        fixture_config = cli_config

        # Descend through keys to the lowest level
        while '.' in fixture_name:
            prefix, suffix = fixture_name.split('.', 1)
            fixture_config = fixture_config.setdefault(prefix, {})  # type: ignore [misc]
            fixture_name = suffix

        # Parse the input as yaml to enable lists and dicts
        value = yaml_parser().load(fixture_value)
        fixture_config[fixture_name] = value  # type: ignore[literal-required]

    ctx.logger.debug(f'CLI config modified through --fixture: {cli_config})')


def _configure_recipe(
        ctx: CLIContext,
        config: RecipeConfig,
        architectures: list[Arch],
        recipe_url: str) -> None:
    """Configure recipe with architecture and reportportal defaults."""
    # Extend dimensions with system architecture but do not override existing settings
    if 'arch' not in config.dimensions:
        config.dimensions['arch'] = []
        for architecture in architectures:
            config.dimensions['arch'].append({'arch': architecture})

    # If RP is not mentioned in the recipe, set a default; explicit null is preserved
    if 'reportportal' not in config.fixtures:
        config.fixtures['reportportal'] = RawRecipeReportPortalConfigDimension()

    # Populate default for config.fixtures['reportportal']['launch_name']
    if ((config.fixtures['reportportal'] is not None) and
            (not config.fixtures['reportportal'].get('launch_name', None))):
        config.fixtures['reportportal']['launch_name'] = os.path.splitext(
            get_url_basename(recipe_url))[0]


def _render_request_attributes(
        request: Request,
        jinja_vars: dict[str, Any]) -> None:
    """Render request attributes as Jinja templates in place.

    Note: 'when' attribute is intentionally not rendered as it was already
    evaluated during build_requests() and contains references to variables
    that may be None, which would cause errors if re-rendered.
    """
    # Render the template variables (ENVIRONMENT and CONTEXT) first. Their values
    # may themselves be Jinja templates (e.g. BUILDS: "{{ ROG.builds|join(' ') }}"),
    # and other attributes (e.g. tmt/testingfarm cli_args) may reference them via
    # filters like 'split' that would otherwise operate on the raw template text.
    # jinja_vars['ENVIRONMENT']/['CONTEXT'] alias request.environment/request.context
    # (see _prepare_jinja_vars_for_request), so rendering them in place resolves both
    # the variables and the corresponding request attributes at once.
    for var in ("ENVIRONMENT", "CONTEXT"):
        mapping = jinja_vars.get(var) or {}
        for (key, value) in mapping.items():
            if key == 'when':
                continue
            mapping[key] = render_template(str(value), **jinja_vars)

    for attr in ("reportportal", "tmt", "testingfarm", "compose", "description"):
        # compose and description values are strings, not dicts
        if attr in ('compose', 'description'):
            value = getattr(request, attr, '')
            # skip when None or empty — str(None) would produce the string
            # "None" which then gets saved as the attribute value
            if not value:
                continue
            new_value = render_template(str(value), **jinja_vars)
            if new_value:
                setattr(request, attr, new_value)
        else:
            # getattr(request, attr) could also be None due to 'attr' being None
            mapping = getattr(request, attr, {}) or {}
            for (key, value) in mapping.items():
                # Skip 'when' key - it was already evaluated and is just metadata
                if key == 'when':
                    continue
                # launch_attributes is a dict
                if key == 'launch_attributes':
                    for (k, v) in value.items():
                        mapping[key][k] = render_template(str(v), **jinja_vars)
                else:
                    mapping[key] = render_template(str(value), **jinja_vars)


def _prepare_jinja_vars_for_request(
        jira_job: JiraJob,
        request: Request,
        issue_fields: Any) -> dict[str, Any]:
    """Prepare Jinja template variables for request rendering."""
    jinja_vars: dict[str, Any] = {
        'EVENT': jira_job.event,
        'ERRATUM': jira_job.erratum,
        'COMPOSE': jira_job.compose,
        'ROG': jira_job.rog,
        'CONTEXT': request.context,
        'ENVIRONMENT': request.environment,
        'ISSUE': issue_fields}

    if request.arch:
        jinja_vars['ARCH'] = request.arch.value

    return jinja_vars


def _get_issue_fields_for_jira(
        ctx: CLIContext,
        jira_job: JiraJob) -> Any:
    """Get Jira issue fields if available, otherwise return empty dict."""
    if jira_job.jira.id and (not jira_job.jira.id.startswith(JIRA_NONE_ID)):
        jira_connection = ctx.get_jira_connection()
        # Templates must only see plain data: live jira library objects carry
        # the authenticated session and callable update()/delete() methods.
        issue_fields = jira_fields_to_template_vars(
            jira_connection.get_connection().issue(jira_job.jira.id).fields)
        issue_fields['id'] = jira_job.jira.id
        short_sleep()
        return issue_fields
    return {}


def _process_jira_job(
        ctx: CLIContext,
        jira_job: JiraJob,
        arch_options: list[str],
        fixtures: list[str],
        no_reportportal: bool,
        rp_launch_uuid: Optional[str] = None,
        extra_tf_cli_args: Optional[str] = None,
        schedule_all: bool = False,
        skip_scheduled: bool = False) -> None:
    """Process a single jira_job and create schedule jobs."""
    from newa import ScheduleJob

    # Skip jira jobs without recipes
    if not jira_job.recipe:
        ctx.logger.info(f'Skipping jira job {jira_job.jira.id} - no recipe specified')
        return

    # Check auto_schedule setting unless overridden by filters or --schedule-all
    #
    # Priority order for scheduling decisions:
    # 1. Filters (--action-id-filter, --issue-id-filter, --action-tag-filter)
    #    - If present, load_jira_jobs() only loads matching jobs
    #    - We then override auto_schedule=False for those matching jobs
    # 2. --schedule-all flag
    #    - Overrides auto_schedule=False for all loaded jobs
    # 3. auto_schedule attribute from recipe
    #    - Default behavior when no filters or --schedule-all
    auto_schedule = getattr(jira_job.recipe, 'auto_schedule', True)
    if not schedule_all and not auto_schedule:
        # Check if filters are being used - they override auto_schedule
        if not (ctx.action_id_filter_pattern or ctx.issue_id_filter_pattern
                or ctx.action_tag_filter_pattern):
            ctx.logger.info(
                f'Skipping jira job {jira_job.jira.id} - auto_schedule is disabled. '
                f'Use --schedule-all or --action-id-filter/--issue-id-filter/'
                f'--action-tag-filter to override.')
            return
        # Filters are present, so we override auto_schedule
        ctx.logger.debug(
            f'Processing jira job {jira_job.jira.id} - overridden by filter.')
    elif schedule_all and not auto_schedule:
        ctx.logger.debug(
            f'Processing jira job {jira_job.jira.id} - overridden by --schedule-all.')

    # Skip jira jobs that have already been scheduled
    if skip_scheduled:
        prefix = ctx.get_schedule_job_file_prefix(jira_job)
        existing = list(ctx.state_dirpath.glob(f"{prefix}*.yaml"))
        if existing:
            ctx.logger.info(
                f'Skipping jira job {jira_job.jira.id} - already scheduled '
                f'({len(existing)} schedule file(s) found)')
            return

    # Initialize ReportPortal connection if --rp-launch-uuid is provided
    rp = None
    launch_metadata: Optional[RawRecipeReportPortalConfigDimension] = None
    if rp_launch_uuid:
        from newa.cli.initialization import initialize_rp_connection
        rp = initialize_rp_connection(ctx)

        # Fetch launch metadata once (outside the request loop)
        ctx.logger.info(f'Fetching ReportPortal launch {rp_launch_uuid}')
        try:
            launch_info = rp.get_launch_info(rp_launch_uuid)
        except ReportPortalError as e:
            ctx.logger.error(
                f'ERROR: Could not find ReportPortal launch {rp_launch_uuid} '
                f'in project {rp.project}: {e}')
            sys.exit(1)

        # Store metadata to apply to all requests
        launch_metadata = RawRecipeReportPortalConfigDimension(
            launch_uuid=rp_launch_uuid,
            launch_url=rp.get_launch_url(rp_launch_uuid),
            launch_name=launch_info['name'],
            launch_description=launch_info.get('description', ''),
            )

        ctx.logger.info(
            f'Configured to reuse existing ReportPortal launch: '
            f'{launch_info["name"]} ({rp_launch_uuid})')

    # Determine compose and architectures
    compose = jira_job.compose.id if jira_job.compose else None
    architectures = _determine_architectures(ctx, arch_options, jira_job, compose)

    # Skip artifacts that target only unsupported architectures. In that case
    # the artifact has an explicitly empty supported-architecture set and there
    # is nothing to schedule it on.
    if (jira_job.erratum or jira_job.rog) and not arch_options and not architectures:
        ctx.logger.info(
            f'Skipping jira job {jira_job.jira.id} - artifact targets only '
            f'unsupported architectures.')
        return

    if arch_options and not architectures:
        ctx.logger.warning(
            f'Skipping jira job {jira_job.jira.id} - none of the requested '
            f'architectures ({", ".join(arch_options)}) can be scheduled on '
            f'compose {compose}.')
        return

    # Prepare initial and CLI configs
    initial_config = _prepare_initial_config(ctx, jira_job, compose)
    cli_config = RawRecipeConfigDimension(
        environment=ctx.cli_environment,
        context=ctx.cli_context)
    ctx.logger.debug(f'CLI config: {cli_config})')

    # Process fixtures
    _process_fixtures(ctx, fixtures, cli_config)

    # Load and configure recipe
    config = RecipeConfig.from_yaml_with_includes(jira_job.recipe.url)
    _configure_recipe(ctx, config, architectures, jira_job.recipe.url)

    # Build requests
    jinja_vars: dict[str, Any] = {
        'EVENT': jira_job.event,
        'ERRATUM': jira_job.erratum,
        'COMPOSE': jira_job.compose,
        'ROG': jira_job.rog,
        }
    requests = list(config.build_requests(initial_config, cli_config, jinja_vars))
    ctx.logger.info(f'{len(requests)} requests have been generated')

    # Get Jira issue fields
    issue_fields = _get_issue_fields_for_jira(ctx, jira_job)

    # Create ScheduleJob for each request
    for request in requests:
        # Clear reportportal attribute when --no-reportportal
        if no_reportportal:
            request.reportportal = None

        # Prepare Jinja variables and render request attributes
        jinja_vars = _prepare_jinja_vars_for_request(jira_job, request, issue_fields)
        _render_request_attributes(request, jinja_vars)

        # Append extra testing-farm args if provided
        if extra_tf_cli_args:
            if not request.testingfarm:
                request.testingfarm = RawRecipeTFConfigDimension()
            existing_args = (request.testingfarm.get('cli_args') or '').strip()
            extra_args_stripped = extra_tf_cli_args.strip()
            if existing_args:
                request.testingfarm['cli_args'] = f"{existing_args} {extra_args_stripped}"
            else:
                request.testingfarm['cli_args'] = extra_args_stripped

        # Apply cached launch metadata if --rp-launch-uuid was provided
        if launch_metadata:
            if not request.reportportal:
                request.reportportal = RawRecipeReportPortalConfigDimension()
            # Update individual fields to satisfy mypy TypedDict requirements
            if 'launch_uuid' in launch_metadata:
                request.reportportal['launch_uuid'] = launch_metadata['launch_uuid']
            if 'launch_url' in launch_metadata:
                request.reportportal['launch_url'] = launch_metadata['launch_url']
            if 'launch_name' in launch_metadata:
                request.reportportal['launch_name'] = launch_metadata['launch_name']
            if 'launch_description' in launch_metadata:
                request.reportportal['launch_description'] = launch_metadata['launch_description']

        # Create and save schedule job
        schedule_job = ScheduleJob(
            event=jira_job.event,
            erratum=jira_job.erratum,
            compose=jira_job.compose,
            rog=jira_job.rog,
            jira=jira_job.jira,
            recipe=jira_job.recipe,
            request=request)
        ctx.save_schedule_job(schedule_job)
