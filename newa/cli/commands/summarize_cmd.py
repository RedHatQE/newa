"""Summarize command for NEWA CLI."""

from typing import Any

import click

from newa import CLIContext, ExecuteJob, ReportPortalError
from newa.cli.constants import JIRA_NONE_ID
from newa.cli.initialization import initialize_rp_connection
from newa.cli.summarize_helpers import (
    collect_launch_details,
    format_jira_issue_details,
    )
from newa.cli.utils import initialize_state_dir
from newa.services.ai_service import AIService, is_anthropic_url
from newa.services.jira_connection import JiraConnection


def fetch_jira_issues_bulk(jira_connection: JiraConnection,
                           issue_keys: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch detailed information for multiple Jira issues in a single query.

    Args:
        jira_connection: JiraConnection instance
        issue_keys: List of Jira issue keys (e.g., ['RHEL-12345', 'RHEL-67890'])

    Returns:
        Dictionary mapping issue key to issue details. For issues that don't exist
        or are restricted, the value will be {'error': 'error message'}
    """
    issue_not_found_error = "Issue either doesn't exist or the access to it is restricted"

    if not issue_keys:
        return {}

    # Remove JIRA_NONE_ID entries if present
    valid_keys = [k for k in issue_keys if k != JIRA_NONE_ID]
    if not valid_keys:
        return {}

    try:
        # Build JQL query to fetch all issues at once
        jql = f"key in ({','.join(valid_keys)})"

        # Use v3 API for both Cloud and Server
        search_result = jira_connection.search_issues_v3(
            jql=jql,
            fields=['summary', 'status', 'components', 'versions', 'fixVersions'],
            max_results=len(valid_keys))

        result = {}
        found_keys = set()

        for issue_data in search_result.get('issues', []):
            key = issue_data['key']
            fields = issue_data['fields']

            # Extract component names (v3 API returns dicts)
            # Filter out entries without a name to avoid empty strings
            components_raw = fields.get('components', [])
            components = [c['name'] for c in components_raw if c.get('name')]

            # Extract version names (v3 API returns dicts)
            # Filter out entries without a name to avoid empty strings
            versions_raw = fields.get('versions', [])
            affects_versions = [v['name'] for v in versions_raw if v.get('name')]

            fix_versions_raw = fields.get('fixVersions', [])
            fix_versions = [v['name'] for v in fix_versions_raw if v.get('name')]

            # Extract status (v3 API returns dict)
            status_raw = fields.get('status', {})
            status = status_raw.get('name', '') if isinstance(status_raw, dict) else ''

            result[key] = {
                'key': key,
                'summary': fields.get('summary', ''),
                'status': status,
                'components': components,
                'affects_versions': affects_versions,
                'fix_versions': fix_versions,
                }
            found_keys.add(key)

        # Mark issues that weren't found as errors (non-existent or restricted)
        for key in valid_keys:
            if key not in found_keys:
                result[key] = {'error': issue_not_found_error}

        return result
    except Exception as e:
        raise Exception(f'Failed to fetch Jira issues: {e}') from e


def process_execute_job_for_summary(
        ctx: CLIContext,
        execute_job: ExecuteJob,
        rp: Any,
        jira_connection: JiraConnection,
        ai_service: AIService,
        preview: bool = False) -> None:
    """Process a single execute job and add AI summary to its Jira issue.

    Args:
        ctx: CLI context
        execute_job: The execute job to process
        rp: ReportPortal service instance
        jira_connection: JiraConnection instance
        ai_service: AI service instance
    """
    jira_id = execute_job.jira.id

    if not preview:
        # Check issue status - skip if Done or Closed
        try:
            jira_client = jira_connection.get_connection()
            issue = jira_client.issue(jira_id)
            issue_status = issue.fields.status.name

            if issue_status in ['Done', 'Closed']:
                ctx.logger.info(
                    f'Skipping {jira_id}: Issue status is {issue_status}')
                return
        except Exception as e:
            ctx.logger.error(f'Error fetching Jira issue {jira_id} status: {e}')
            return

    # Check if the execute job has ReportPortal launch metadata
    if not execute_job.request.reportportal:
        ctx.logger.debug(
            f'Skipping {jira_id}: No ReportPortal launch metadata in execute job')
        return

    launch_uuid = execute_job.request.reportportal.get('launch_uuid')
    if not launch_uuid:
        ctx.logger.debug(f'Skipping {jira_id}: No launch_uuid in ReportPortal metadata')
        return

    ctx.logger.info(f'Processing {jira_id} with RP launch {launch_uuid}')

    # Get launch info to convert UUID to ID
    try:
        launch_info = rp.get_launch_info(launch_uuid)
        launch_id = launch_info['id']
    except ReportPortalError as e:
        ctx.logger.error(f'Error getting launch info for {launch_uuid}: {e}')
        return

    # Collect launch details
    ctx.logger.info(f'Collecting data from RP launch {launch_id}')
    output_lines, all_jira_issues = collect_launch_details(
        rp, ctx.settings.rp_url, ctx.settings.rp_project, launch_id, ctx.logger)

    # Fetch and format Jira issue details
    if all_jira_issues:
        ctx.logger.info(f'Fetching details for {len(all_jira_issues)} Jira issues')
        jira_issues_data = fetch_jira_issues_bulk(jira_connection, list(all_jira_issues))
        output_lines.extend(format_jira_issue_details(jira_issues_data))

    # Combine all output into a single string for AI processing
    user_message = '\n'.join(output_lines)

    # Query AI model
    ctx.logger.info(f'Querying AI model for summary of RP launch {launch_uuid}')
    try:
        # Use custom system prompt from config if provided, otherwise use default
        system_prompt = ctx.settings.ai_system_prompt or None
        ai_summary = ai_service.query_ai_model(user_message, system_prompt=system_prompt)
    except Exception as e:
        ctx.logger.error(f'Error querying AI model: {e}')
        return

    comment = f"NEWA AI-generated ReportPortal launch summary:\n\n{ai_summary}"
    if preview:
        click.echo(comment)
        return

    # Sanitize comment for Jira Cloud to prevent auto-linking
    comment = jira_connection.sanitize_comment(comment)

    # Add comment to Jira issue
    if ctx.settings.jira_enable_comments:
        ctx.logger.info(f'Adding AI summary comment to {jira_id}')
        try:
            jira_client = jira_connection.get_connection()
            jira_client.add_comment(
                jira_id,
                comment,
                visibility={
                    'type': 'group',
                    'value': execute_job.jira.group}
                if execute_job.jira.group else None)
            ctx.logger.info(f'Successfully added AI summary to {jira_id}')
        except Exception as e:
            ctx.logger.error(f'Error adding comment to Jira issue {jira_id}: {e}')


@click.command(name='summarize')
@click.option(
    '--preview',
    is_flag=True,
    default=False,
    help='Prints summary to STDOUT instead of updating a Jira issue',
    )
@click.pass_obj
def cmd_summarize(ctx: CLIContext, preview: bool) -> None:
    """
    Generate AI summaries of ReportPortal launches and update Jira issues.

    This command:
    1. Loads execute jobs from state directory
    2. For each job with ReportPortal launch metadata:
       - Collects test execution data from ReportPortal
       - Generates AI summary using configured AI service
       - Updates the corresponding Jira issue with the summary
    """
    ctx.enter_command('summarize')

    # Initialize state directory
    initialize_state_dir(ctx)

    # Load execute jobs
    all_execute_jobs = list(ctx.load_execute_jobs(filter_actions=True))
    if not all_execute_jobs:
        ctx.logger.warning('Warning: There are no execute jobs to summarize')
        return

    # Check AI configuration
    # Require either API token, OAuth2 client secret file, or Vertex AI URL (uses ADC)
    has_api_token = bool(ctx.settings.ai_api_token)
    has_oauth2 = bool(ctx.settings.ai_oauth2_client_secret_file)
    is_vertex = 'aiplatform.googleapis.com' in ctx.settings.ai_api_url

    if not ctx.settings.ai_api_url:
        ctx.logger.error(
            'AI API URL must be configured in newa.conf [ai] section or '
            'via NEWA_AI_API_URL environment variable')
        return

    if not has_api_token and not has_oauth2 and not is_vertex:
        ctx.logger.error(
            'AI authentication must be configured with either:\n'
            '  - API token (api_token in [ai] section or NEWA_AI_API_TOKEN env var), or\n'
            '  - OAuth2 (oauth2_client_secret_file in [ai] section or '
            'NEWA_AI_OAUTH2_CLIENT_SECRET_FILE env var), or\n'
            '  - Vertex AI URL (uses Application Default Credentials)')
        return

    # Anthropic Messages endpoints authenticate with the API key only
    if is_anthropic_url(ctx.settings.ai_api_url) and not has_api_token:
        ctx.logger.error(
            'Anthropic Messages API endpoints require an API token: '
            'api_token in [ai] section or NEWA_AI_API_TOKEN env var')
        return

    # Initialize services
    rp = initialize_rp_connection(ctx) if ctx.settings.rp_url else None
    if not rp:
        ctx.logger.error('ReportPortal URL must be configured to use summarize command')
        return

    jira_connection = ctx.get_jira_connection()

    ai_service = AIService(
        api_url=ctx.settings.ai_api_url,
        api_token=ctx.settings.ai_api_token,
        model=ctx.settings.ai_api_model,
        oauth2_client_secret_file=ctx.settings.ai_oauth2_client_secret_file,
        oauth2_scopes=ctx.settings.ai_oauth2_scopes,
        oauth2_token_file=ctx.settings.ai_oauth2_token_file)

    # Track processed launch UUIDs to avoid duplicate summaries
    processed_launches: set[str] = set()

    # Process each execute job
    for execute_job in all_execute_jobs:
        try:
            # Check if launch has already been processed
            if execute_job.request.reportportal:
                launch_uuid = execute_job.request.reportportal.get('launch_uuid')
                if launch_uuid and launch_uuid in processed_launches:
                    ctx.logger.debug(
                        f'Skipping {execute_job.jira.id}: RP launch {launch_uuid} '
                        'already processed')
                    continue

            # When we do not have an actual Jira issue do the preview only
            if execute_job.jira.id.startswith(JIRA_NONE_ID):
                preview = True

            process_execute_job_for_summary(
                ctx, execute_job, rp, jira_connection, ai_service, preview)

            # Mark launch as processed
            if execute_job.request.reportportal:
                launch_uuid = execute_job.request.reportportal.get('launch_uuid')
                if launch_uuid:
                    processed_launches.add(launch_uuid)

        except Exception as e:
            ctx.logger.error(
                f'Error processing execute job {execute_job.id}: {e}')
            continue

    ctx.logger.info('Summarize command completed')
