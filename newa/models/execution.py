"""Test execution and request models."""

import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterator
from typing import TYPE_CHECKING, Optional

try:
    from attrs import define, field
except ModuleNotFoundError:
    from attr import define, field

from newa.models.base import (
    TF_REQUEST_FINISHED_STATES,
    Arch,
    Cloneable,
    ExecuteHow,
    RequestResult,
    Serializable,
    )
from newa.models.recipes import (
    RawRecipeReportPortalConfigDimension,
    RawRecipeTFConfigDimension,
    RawRecipeTmtConfigDimension,
    RecipeContext,
    RecipeEnvironment,
    )
from newa.utils.helpers import no_tls_verify
from newa.utils.http import ResponseContentType, get_request

if TYPE_CHECKING:
    from typing import Any

    from newa.models.settings import CLIContext


def global_request_counter() -> Iterator[int]:
    i = 1
    while True:
        yield i
        i += 1


gen_global_request_counter = global_request_counter()


def _shell_escape_quotes(value: str) -> str:
    """Return how ``value`` appears inside a single-quoted shell string."""
    return value.replace("'", "'\"'\"'")


def redact_secrets(text: str, ctx: 'CLIContext') -> str:
    """
    Replace known secrets (ReportPortal and Testing Farm tokens) with ``***``.

    In generated commands a secret may be shell-quoted once or twice, which
    changes how any ``'`` in it is written, and shells or other tools may echo
    it with backslash-escaped quotes (``\\'``, ``\\"``, ``$'...'``), so those
    forms are redacted too.
    """
    forms: set[str] = set()
    for secret in (ctx.settings.rp_token, ctx.settings.tf_token):
        # an unset secret is an empty string, replacing it would mangle the text
        if secret:
            once = _shell_escape_quotes(secret)
            backslashed = secret.replace("'", "\\'")
            forms.update({
                secret,
                once,
                _shell_escape_quotes(once),
                backslashed,
                secret.replace('"', '\\"'),
                backslashed.replace('"', '\\"'),
                })
    # longest first, so a secret containing another one is not left partially visible
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, '***')
    return text


def build_clean_environment(additional_vars: Optional[dict[str, str]] = None) -> dict[str, str]:
    """
    Build a clean environment for subprocess execution with only whitelisted variables.

    This prevents leaking sensitive NEWA_* and other credentials to subprocess calls.
    Only explicitly needed environment variables are included.

    Args:
        additional_vars: Optional dictionary of additional variables to include/override

    Returns:
        Dictionary with whitelisted environment variables
    """
    # Whitelist of environment variables to pass through
    passthrough_vars = [
        'TESTING_FARM_API_TOKEN',  # Required by testing-farm CLI for authentication
        'PATH',                     # Required to find executables
        'HOME',                     # May be needed by CLI tools for config
        'USER',                     # May be needed by some tools
        'LANG',                     # Locale settings
        'LC_ALL',                   # Locale settings
        # Proxy and SSL certificate configuration for proxied environments
        'HTTP_PROXY',               # HTTP proxy server
        'http_proxy',               # HTTP proxy server (lowercase variant)
        'HTTPS_PROXY',              # HTTPS proxy server
        'https_proxy',              # HTTPS proxy server (lowercase variant)
        'NO_PROXY',                 # Proxy bypass list
        'no_proxy',                 # Proxy bypass list (lowercase variant)
        'REQUESTS_CA_BUNDLE',       # Custom CA bundle for SSL verification
        'SSL_CERT_FILE',            # SSL certificate file
        'SSL_CERT_DIR',             # SSL certificate directory
        ]

    env: dict[str, str] = {}

    # Copy whitelisted variables from current environment if they exist
    for var in passthrough_vars:
        value = os.environ.get(var)
        if value is not None:
            env[var] = value

    # Always disable colors and TTY for subprocess consistency
    env['NO_COLOR'] = "1"
    env['NO_TTY'] = "1"

    # Add/override with any additional variables
    if additional_vars:
        env.update(additional_vars)

    return env


def _quote(value: object) -> str:
    """Quote a single value for the shell."""
    return shlex.quote(str(value))


def _quote_assignment(key: str, value: object) -> str:
    """
    Quote a ``KEY=VALUE`` assignment for ``-c``/``-e``-style options.

    Both the testing-farm and tmt CLIs pass each such option through
    ``shlex.split()`` once more, so the assignment is quoted twice: once for
    that split and once for the shell. The value then arrives unchanged,
    even when it contains spaces or quote characters.
    """
    return shlex.quote(shlex.quote(f'{key}={value}'))


@define
class Request(Cloneable, Serializable):
    """A test job request configuration"""

    id: str
    context: RecipeContext = field(factory=dict)
    environment: RecipeEnvironment = field(factory=dict)
    arch: Optional[Arch] = field(converter=Arch, default=Arch.X86_64)
    compose: Optional[str] = None
    description: Optional[str] = None
    tmt: Optional[RawRecipeTmtConfigDimension] = None
    testingfarm: Optional[RawRecipeTFConfigDimension] = None
    reportportal: Optional[RawRecipeReportPortalConfigDimension] = None
    # TODO: 'when' not really needed, adding it to silent the linter
    when: Optional[str] = None
    how: Optional[ExecuteHow] = field(converter=ExecuteHow, default=ExecuteHow.TESTING_FARM)

    def fetch_details(self) -> None:
        raise NotImplementedError

    def generate_tf_exec_command(self, ctx: 'CLIContext') -> tuple[list[str], dict[str, str]]:
        environment: dict[str, str] = {
            'NO_COLOR': 'yes',
            }
        command: list[str] = [
            'testing-farm', 'request', '--no-wait',
            '--context',
            _quote_assignment('newa_batch', self.get_hash(ctx.timestamp)),
            ]
        # set ReportPortal related parameters only when reportportal attribute is not empty
        if self.reportportal:
            rp_token = ctx.settings.rp_token
            rp_url = ctx.settings.rp_url
            rp_project = ctx.settings.rp_project
            rp_test_param_filter = ctx.settings.rp_test_param_filter
            rp_launch = self.reportportal.get("launch_uuid", None)
            if not rp_token:
                raise Exception('ERROR: ReportPortal token is not set')
            if not rp_url:
                raise Exception('ERROR: ReportPortal URL is not set')
            if not rp_project:
                raise Exception('ERROR: ReportPortal project is not set')
            if not self.reportportal.get('launch_name', None):
                raise Exception('ERROR: ReportPortal launch name is not specified')
            command += ['--tmt-environment',
                        _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_TOKEN', rp_token),
                        '--tmt-environment',
                        _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_URL', rp_url),
                        '--tmt-environment',
                        _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_PROJECT', rp_project),
                        '--tmt-environment',
                        _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_UPLOAD_TO_LAUNCH',
                                          rp_launch),
                        '--tmt-environment',
                        _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_LAUNCH',
                                          self.reportportal["launch_name"]),
                        '--tmt-environment',
                        'TMT_PLUGIN_REPORT_REPORTPORTAL_SUITE_PER_PLAN=1',
                        '--context',
                        'newa_report_rp=1',
                        ]
            if no_tls_verify():
                # propagate the disabled TLS verification to tmt's
                # reportportal plugin running in the Testing Farm request
                command += ['--tmt-environment',
                            'TMT_PLUGIN_REPORT_REPORTPORTAL_SSL_VERIFY=false']
            desc = (self.reportportal.get("suite_description", None)
                    or self.description)
            if desc:
                # we are intentionally using suite_description, not launch description
                # as due to SUITE_PER_PLAN enabled the launch description will end up
                # in suite description as well once
                # https://github.com/teemtee/tmt/issues/2990 is implemented
                command += [
                    '--tmt-environment',
                    _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_LAUNCH_DESCRIPTION', desc)]
            if rp_test_param_filter:
                command += ['--tmt-environment',
                            _quote_assignment('TMT_PLUGIN_REPORT_REPORTPORTAL_EXCLUDE_VARIABLES',
                                              rp_test_param_filter)]
        # check compose
        if not self.compose:
            raise Exception('ERROR: compose is not specified for the request')
        command += ['--compose', _quote(self.compose)]
        # process tmt related settings
        if not self.tmt:
            raise Exception('ERROR: tmt settings is not specified for the request')
        if not self.tmt.get("url", None):
            raise Exception('ERROR: tmt "url" is not specified for the request')
        if self.tmt['url']:
            command += ['--git-url', _quote(self.tmt['url'])]
        if self.tmt.get("ref") and self.tmt['ref']:
            command += ['--git-ref', _quote(self.tmt['ref'])]
        if self.tmt.get("path") and self.tmt['path']:
            command += ['--path', _quote(self.tmt['path'])]
        if self.tmt.get("plan") and self.tmt['plan']:
            command += ['--plan', _quote(self.tmt['plan'])]
        if self.tmt.get("plan_filter") and self.tmt['plan_filter']:
            command += ['--plan-filter', _quote(self.tmt['plan_filter'])]
        # process Testing Farm related settings
        # cli_args is intentionally a raw shell fragment carrying any number
        # of extra options, so it is not quoted
        if self.testingfarm and self.testingfarm['cli_args']:
            command += [self.testingfarm['cli_args']]
        # process arch
        if self.arch:
            command += ['--arch', _quote(self.arch.value)]
        # newa request ID
        command += ['-c', _quote_assignment('newa_req', self.id)]
        # process context
        if self.context:
            for k, v in self.context.items():
                command += ['-c', _quote_assignment(k, v)]
        # process environment
        if self.environment:
            for k, v in self.environment.items():
                command += ['-e', _quote_assignment(k, v)]

        return command, environment

    def initiate_tf_request(self, ctx: 'CLIContext') -> 'TFRequest':
        command, environment = self.generate_tf_exec_command(ctx)
        # build clean environment with only whitelisted variables
        env = build_clean_environment(additional_vars=environment)
        if not command:
            raise Exception("Failed to generate testing-farm command")
        process = subprocess.run(
            ' '.join(command),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=True)
        output = process.stdout
        r = re.search('api (https://[\\S]*)', output)
        if not r:
            # the shell may echo the whole command line, including tokens
            raise Exception(f"TF request failed:\n{redact_secrets(output, ctx)}\n")
        api = r.group(1).strip()
        request_uuid = api.split('/')[-1]
        return TFRequest(api=api, uuid=request_uuid)

    def generate_tmt_exec_command(self, ctx: 'CLIContext') -> tuple[list[str], dict[str, str]]:
        # beginning of the tmt command
        command: list[str] = ['tmt']
        # newa request ID
        command += ['-c', _quote_assignment('newa_req', self.id)]
        command += ['-c', _quote_assignment('newa_batch', self.get_hash(ctx.timestamp))]
        # process context
        if self.context:
            for k, v in self.context.items():
                command += ['-c', _quote_assignment(k, v)]
        # process envvars
        environment: dict[str, str] = {}
        if self.reportportal:
            # add newa_report_rp context
            command += ['-c', 'newa_report_rp=1']
            # reportportal settings will be passed through envvars
            rp_token = ctx.settings.rp_token
            rp_url = ctx.settings.rp_url
            rp_project = ctx.settings.rp_project
            rp_test_param_filter = ctx.settings.rp_test_param_filter
            rp_launch = self.reportportal.get("launch_uuid", None)
            if not rp_token:
                raise Exception('ERROR: ReportPortal token is not set')
            if not rp_url:
                raise Exception('ERROR: ReportPortal URL is not set')
            if not rp_project:
                raise Exception('ERROR: ReportPortal project is not set')
            if (not self.reportportal) or (not self.reportportal['launch_name']):
                raise Exception('ERROR: ReportPortal launch name is not specified')
            environment.update({
                'TMT_PLUGIN_REPORT_REPORTPORTAL_TOKEN': f"{rp_token}",
                'TMT_PLUGIN_REPORT_REPORTPORTAL_URL': f"{rp_url}",
                'TMT_PLUGIN_REPORT_REPORTPORTAL_PROJECT': f"{rp_project}",
                'TMT_PLUGIN_REPORT_REPORTPORTAL_UPLOAD_TO_LAUNCH': f"{rp_launch}",
                'TMT_PLUGIN_REPORT_REPORTPORTAL_LAUNCH': f"{self.reportportal['launch_name']}",
                'TMT_PLUGIN_REPORT_REPORTPORTAL_SUITE_PER_PLAN': '1',
                })
            if no_tls_verify():
                # propagate the disabled TLS verification to tmt's
                # reportportal plugin running locally
                environment['TMT_PLUGIN_REPORT_REPORTPORTAL_SSL_VERIFY'] = 'false'
            desc = (self.reportportal.get("suite_description", None)
                    or self.description)
            if desc:
                # we are intentionally using suite_description, not launch description
                # as due to SUITE_PER_PLAN enabled the launch description will end up
                # in suite description as well once
                # https://github.com/teemtee/tmt/issues/2990 is implemented
                environment['TMT_PLUGIN_REPORT_REPORTPORTAL_LAUNCH_DESCRIPTION'] = f"{desc}"
            if rp_test_param_filter:
                environment['TMT_PLUGIN_REPORT_REPORTPORTAL_EXCLUDE_VARIABLES'] = \
                    f"{rp_test_param_filter}"
        # tmt run --all
        command += ['run']
        # process environment
        if self.environment:
            for k, v in self.environment.items():
                # TMT_ variables will be passed to tmt itself
                if k.startswith('TMT_'):
                    environment[k] = v
                else:
                    command += ['-e', _quote_assignment(k, v)]
        # process tmt related settings
        if not self.tmt:
            raise Exception('ERROR: tmt settings is not specified for the request')
        if not self.tmt.get("url", None):
            raise Exception('ERROR: tmt "url" is not specified for the request')
        if self.tmt.get("plan", None) or self.tmt.get("plan_filter", None):
            command += ['plan']
            if self.tmt.get("plan", None):
                command += ['--name', _quote(self.tmt["plan"])]
            if self.tmt.get("plan_filter", None):
                command += ['--filter', _quote(self.tmt["plan_filter"])]
        # add tmt cmd args
        if self.tmt.get("cli_args", None):
            command += [f'{self.tmt["cli_args"]}']
        else:
            command += ['discover', 'provision', 'prepare', 'execute', 'report', 'finish']
        # process reportportal configuration
        return command, environment


@define
class TFRequest(Cloneable, Serializable):
    """A class representing plain Testing Farm request"""

    api: str
    uuid: str
    details: Optional[dict[str, 'Any']] = None

    def cancel(self, ctx: 'CLIContext') -> None:
        # build clean environment with only whitelisted variables
        env = build_clean_environment()
        command: list[str] = ['testing-farm', 'cancel', self.uuid]
        try:
            process = subprocess.run(
                command,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True)
        except OSError as e:
            # e.g. the testing-farm CLI is not installed
            ctx.logger.error(f'Failed cancelling TF request {self.uuid}: {e}')
            return
        output = process.stdout
        if 'cancellation requested' in output:
            ctx.logger.info(f'Cancellation of TF request {self.uuid} requested.')
        elif 'already canceled' in output:
            ctx.logger.info(f'TF request {self.uuid} has been already cancelled.')
        elif 'already finished' in output:
            ctx.logger.info(f'TF request {self.uuid} has been already finished.')
        else:
            ctx.logger.error(f'Failed cancelling TF request {self.uuid}.')
            ctx.logger.debug(output)

    def fetch_details(self) -> None:
        self.details = get_request(
            url=self.api,
            response_content=ResponseContentType.JSON)

    def is_finished(self) -> bool:
        return bool(self.details and self.details.get('state', None) in TF_REQUEST_FINISHED_STATES)


def check_tf_cli_version(ctx: 'CLIContext') -> None:
    # build clean environment with only whitelisted variables
    env = build_clean_environment()
    command: list[str] = ['testing-farm', 'version']
    process = subprocess.run(
        ' '.join(command),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        shell=True)
    output = process.stdout
    output = output.strip()
    m = re.search(r'([0-9]+)\.([0-9]+)\.([0-9]+)', output)
    if m:
        a, b, c = map(int, m.groups())
    else:
        raise Exception(f"Cannot get testing-farm CLI version, got '{output}'.")
    # versions 0.0.20 and lower are too old
    if a == 0 and b == 0 and c <= 20:
        ctx.logger.error(f"testing-farm CLI version {a}.{b}.{c} is too old, please update.")
        sys.exit(1)


@define
class Execution(Cloneable, Serializable):  # type: ignore [no-untyped-def]
    """A test job execution"""

    batch_id: str
    state: Optional[str] = None
    result: Optional[RequestResult] = field(  # type: ignore[var-annotated]
        converter=lambda x: RequestResult.NONE if not x else x if isinstance(
            x, RequestResult) else RequestResult(x), default=RequestResult.NONE)
    request_uuid: Optional[str] = None
    request_api: Optional[str] = None
    artifacts_url: Optional[str] = None
    command: Optional[str] = None
    # Set once the final result of this request has been reported (Jira etc.).
    # A restarted request gets a new execution, which resets the flag.
    reported: bool = False

    def fetch_details(self) -> None:
        raise NotImplementedError
