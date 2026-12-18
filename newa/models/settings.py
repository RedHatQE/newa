"""Settings and CLI context models."""

import contextlib
import logging
import os
import shlex
import subprocess
from collections.abc import Iterable, Iterator
from configparser import ConfigParser
from importlib.metadata import entry_points
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from re import Pattern
from types import ModuleType
from typing import TYPE_CHECKING, Optional, Protocol, TypeVar, Union

try:
    from attrs import define, field
except ModuleNotFoundError:
    from attr import define, field

from newa.models.events import InitialErratum
from newa.models.execution import RequestResult
from newa.models.recipes import RecipeContext, RecipeEnvironment

if TYPE_CHECKING:
    from newa.cli.tag_filter import TagFilter
    from newa.models.jobs import ArtifactJob, ExecuteJob, JiraJob, ScheduleJob
    from newa.services.jira_connection import JiraConnection

# File prefixes for different job types
EVENT_FILE_PREFIX = 'event-'
INIT_FILE_PREFIX = 'init-'
JIRA_FILE_PREFIX = 'jira-'
SCHEDULE_FILE_PREFIX = 'schedule-'
EXECUTE_FILE_PREFIX = 'execute-'

STATEDIR_TOPDIR = Path('/var/tmp/newa')

SettingsT = TypeVar('SettingsT', bound='Settings')


class SecretError(RuntimeError):
    """Raised when an external secret reference cannot be resolved."""


class SecretBackend(Protocol):
    """A store able to resolve one scheme of secret reference."""

    scheme: str

    def resolve(self, ref: str) -> str:
        """Resolve ``ref`` (the part after ``<scheme>:``) to a secret."""
        ...


class SecretResolver(Protocol):
    """Resolve a complete secret reference such as ``bw://Item/Field``."""

    def resolve(self, ref: str) -> str:
        ...


@define(frozen=True, repr=False)
class Secret:
    """A setting that is resolved from an external store on first use.

    ``raw`` is either a literal value or a reference such as
    ``file:///run/secrets/jira`` or ``cmd:pass show newa/rp``.  Literal
    values are stored with ``resolver=None`` and returned unchanged, so a
    secret is contacted only when the code that needs it calls :meth:`get`.
    Neither ``repr()`` nor ``str()`` ever shows the value.
    """

    raw: str
    source: str
    resolver: Optional[SecretResolver] = field(default=None, repr=False)
    _value: Optional[str] = field(default=None, init=False, repr=False, eq=False)

    def get(self) -> str:
        """Return the secret value, resolving and memoizing it on first use."""
        value = self._value
        if value is None:
            if self.resolver is None:
                value = self.raw
            else:
                value = self.resolver.resolve(self.raw)
            object.__setattr__(self, '_value', value)
        return value

    def __repr__(self) -> str:
        return 'Secret(***)'

    def __str__(self) -> str:
        return 'Secret(***)'


@define
class FileBackend:
    """Read a secret from a file, e.g. ``file:///run/secrets/jira``.

    This covers secrets mounted by k8s, podman or OpenShift.
    """

    scheme: str = field(default='file', init=False)

    def resolve(self, ref: str) -> str:
        path = ref[2:] if ref.startswith('//') else ref
        if not path:
            raise SecretError('empty file: secret reference')
        try:
            value = Path(path).read_text(encoding='utf-8')
        except OSError as exc:
            raise SecretError(
                f'cannot read secret file {path!r}: {exc}') from exc
        value = value.rstrip('\r\n')
        if not value:
            raise SecretError(f'secret file {path!r} is empty')
        return value


@define
class CommandBackend:
    """Run a command and use its stdout, e.g. ``cmd:pass show newa/rp``.

    The command is split with :func:`shlex.split` and run without a shell, so
    quoting works as usual but shell metacharacters are not interpreted.
    """

    scheme: str = field(default='cmd', init=False)

    def resolve(self, ref: str) -> str:
        argv = shlex.split(ref)
        if not argv:
            raise SecretError('empty cmd: secret reference')
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise SecretError(f'cannot run {argv[0]!r}: {exc}') from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise SecretError(
                f'command {argv[0]!r} exited with {proc.returncode}: '
                f'{detail}')
        value = proc.stdout.rstrip('\r\n')
        if not value:
            raise SecretError(f'command {argv[0]!r} produced no output')
        return value


_bw_module: Optional[ModuleType] = None


def _bw_credentials_path() -> Path:
    """Find the user's ``bw_credentials.py`` without touching ``sys.path``."""
    explicit = os.environ.get('BW_CREDENTIALS_FILE')
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise SecretError(
                f'BW_CREDENTIALS_FILE={explicit!r} is not a file')
        return path

    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    directory = os.environ.get('BW_CREDENTIALS_DIR')
    if directory:
        candidates.append(Path(directory) / 'bw_credentials.py')
    candidates.extend([
        here / 'bw_credentials.py',
        here / 'script' / 'bw_credentials.py',
        # Source checkout: newa/models/settings.py -> repository root.
        here.parent.parent / 'bw_credentials.py',
        ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SecretError(
        'bw_credentials.py not found; point BW_CREDENTIALS_FILE or '
        'BW_CREDENTIALS_DIR at it')


def _load_bw_credentials() -> ModuleType:
    """Import the user's ``bw_credentials.py`` lazily and safely.

    The module is loaded under a private name, so it cannot shadow standard
    library or third-party modules.  Import errors are reported instead of
    being swallowed as "file not found".
    """
    global _bw_module
    if _bw_module is not None:
        return _bw_module

    path = _bw_credentials_path()
    spec = spec_from_file_location('_newa_bw_credentials', path)
    if spec is None or spec.loader is None:
        raise SecretError(f'cannot load bw_credentials.py from {path}')
    module = module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise SecretError(f'cannot import {path}: {exc}') from exc
    if not callable(getattr(module, 'credential', None)):
        raise SecretError(
            f'{path} does not define a callable credential(item, field)')
    _bw_module = module
    return module


@define
class BitwardenBackend:
    """Read a secret through the user's ``bw_credentials.py`` helper.

    The reference has the form ``bw://<item>/<field>`` and both parts are
    passed to the helper unchanged.  The helper is imported only when this
    backend is used, so commands that do not need a credential never unlock
    the vault.
    """

    scheme: str = field(default='bw', init=False)

    def resolve(self, ref: str) -> str:
        target = ref[2:] if ref.startswith('//') else ref
        item, sep, field_name = target.rpartition('/')
        item, field_name = item.strip(), field_name.strip()
        if not sep or not item or not field_name:
            raise SecretError(
                f'invalid Bitwarden reference {ref!r}; '
                'expected bw://<item>/<field>')
        module = _load_bw_credentials()
        try:
            value = module.credential(item, field_name)
        except Exception as exc:
            raise SecretError(
                f'cannot read {item!r}/{field_name!r} from Bitwarden: '
                f'{exc}') from exc
        if not value:
            raise SecretError(
                f'Bitwarden field {field_name!r} on {item!r} is empty')
        return str(value)


_SECRET_BACKENDS: dict[str, SecretBackend] = {
    backend.scheme: backend
    for backend in (FileBackend(), CommandBackend(), BitwardenBackend())
    }


def register_secret_backend(backend: SecretBackend) -> None:
    """Register or replace the backend for ``backend.scheme``."""
    _SECRET_BACKENDS[backend.scheme] = backend


ENTRY_POINT_GROUP = 'newa.secret_backends'
_entry_points_loaded: bool = False


def _load_entry_point_backends() -> None:
    """Register backends advertised through ``newa.secret_backends``.

    Entry points are inspected only when an otherwise unknown scheme is used,
    so a broken third-party backend cannot affect commands that never resolve
    a secret, or that use a built-in backend.
    """
    global _entry_points_loaded
    if _entry_points_loaded:
        return
    _entry_points_loaded = True

    try:
        discovered = entry_points()
    except Exception as exc:
        raise SecretError(
            f'cannot enumerate {ENTRY_POINT_GROUP} entry points: '
            f'{exc}') from exc

    # importlib.metadata exposes EntryPoints.select() on Python 3.10+ and a
    # mapping on 3.9; support both without a version check.
    select = getattr(discovered, 'select', None)
    if callable(select):
        selected = select(group=ENTRY_POINT_GROUP)
    else:
        getter = getattr(discovered, 'get', None)
        selected = getter(ENTRY_POINT_GROUP, []) if callable(getter) else []

    for entry_point in selected:
        try:
            backend = entry_point.load()
        except Exception as exc:
            raise SecretError(
                f'cannot load secret backend {entry_point.name!r} '
                f'({entry_point.value}): {exc}') from exc
        scheme = getattr(backend, 'scheme', None)
        if not isinstance(scheme, str) or \
                not callable(getattr(backend, 'resolve', None)):
            raise SecretError(
                f'secret backend {entry_point.name!r} must define a string '
                '"scheme" and a resolve(ref) method')
        register_secret_backend(backend)


class _RegistryResolver:
    """Dispatch a reference to the backend registered for its scheme."""

    def resolve(self, ref: str) -> str:
        scheme, sep, target = ref.partition(':')
        if not sep:
            raise SecretError(
                f'invalid secret reference {ref!r}: missing <scheme>: '
                'prefix')
        backend = _SECRET_BACKENDS.get(scheme)
        if backend is None:
            # Built-ins are looked up first; plugins are only consulted for
            # an unknown scheme.
            _load_entry_point_backends()
            backend = _SECRET_BACKENDS.get(scheme)
        if backend is None:
            known = ', '.join(sorted(_SECRET_BACKENDS))
            raise SecretError(
                f'unknown secret scheme {scheme!r} in {ref!r}; '
                f'known schemes: {known}')
        return backend.resolve(target)


_RESOLVER: SecretResolver = _RegistryResolver()


def _coerce_secret(value: Union[Secret, str]) -> Secret:
    """Let ``Settings(jira_token='literal')`` keep working."""
    if isinstance(value, Secret):
        return value
    return Secret(raw=value, source='direct assignment', resolver=None)


def _default_secret() -> Secret:
    return Secret(raw='', source='built-in default', resolver=None)


@define
class EventFilter:
    """Represents a single event/artifact filter."""

    object_type: str  # 'compose', 'erratum', or 'rog'
    attribute: str  # 'id' or 'release'
    pattern: Pattern[str]


@define
class Settings:  # type: ignore[no-untyped-def]
    """Class storing newa settings."""

    newa_statedir_topdir: Path = field(  # type: ignore[var-annotated]
        factory=Path, converter=lambda p: Path(p) if p else STATEDIR_TOPDIR)
    newa_clear_on_subcommand: bool = False
    newa_color_config: str = ''
    et_url: str = ''
    et_enable_comments: bool = False
    et_deduplicate_releases: bool = True
    rog_enable_comments: bool = False
    jira_enable_comments: bool = True
    rp_url: str = ''
    _rp_token: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    rp_project: str = ''
    rp_test_param_filter: str = ''
    rp_launch_descr_chars_limit: str = ''
    jira_url: str = ''
    _jira_token: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    _jira_email: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    jira_project: str = ''
    _tf_token: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    tf_recheck_delay: str = ''
    _rog_token: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    ai_api_url: str = ''
    _ai_api_token: Secret = field(
        factory=_default_secret, converter=_coerce_secret, repr=False)
    ai_api_model: str = ''
    ai_system_prompt: str = ''
    ai_oauth2_client_secret_file: str = ''
    ai_oauth2_scopes: str = ''
    ai_oauth2_token_file: str = ''
    # Provenance of each loaded value, keyed by config path (e.g. 'testingfarm/token').
    # Populated by Settings.load(); empty when Settings is constructed directly.
    value_sources: dict[str, str] = field(factory=dict)
    # Configuration file passed to Settings.load(), whether it was actually read
    # and, if not, why ('not found' or 'not readable') as observed during loading.
    config_file: Optional[Path] = None
    config_file_loaded: bool = False
    config_file_error: str = ''

    # Credentials stay unresolved until these properties are read.  Code that
    # needs a token (e.g. building the Jira connection) gets it here, while
    # commands that never touch it never contact the external store.
    @property
    def rp_token(self) -> str:
        return self._rp_token.get()

    @property
    def jira_token(self) -> str:
        return self._jira_token.get()

    @property
    def jira_email(self) -> str:
        return self._jira_email.get()

    @property
    def tf_token(self) -> str:
        return self._tf_token.get()

    @property
    def rog_token(self) -> str:
        return self._rog_token.get()

    @property
    def ai_api_token(self) -> str:
        return self._ai_api_token.get()

    def get(self, key: str, default: str = '') -> str:
        return str(getattr(self, key, default))

    def describe_source(self, path: str) -> str:
        """Human-readable description of where a setting's value came from.

        ``path`` is the config path passed to the loader (e.g.
        ``'testingfarm/token'``). Returns a string such as
        ``environment variable $TESTING_FARM_API_TOKEN``,
        ``config file [testingfarm] token`` or ``built-in default``.
        For references the target is included too, e.g.
        ``config file [jira] token_ref -> bw://Jira/PAT``.
        """
        return self.value_sources.get(path, 'built-in default')

    def describe_config_file(self) -> str:
        """Human-readable description of the configuration file in use."""
        if self.config_file is None:
            return 'none'
        if self.config_file_loaded:
            return str(self.config_file)
        return f'{self.config_file} ({self.config_file_error or "not found"}, ignored)'

    @staticmethod
    def _config_file_error(config_file: Path) -> str:
        """Explain why ConfigParser could not read ``config_file``.

        Uses ``stat()`` rather than ``Path.exists()``, which raises
        ``PermissionError`` on Python < 3.12 when a parent directory is not
        searchable; such a path is reported as not readable instead.
        """
        try:
            config_file.stat()
        except (FileNotFoundError, NotADirectoryError):
            return 'not found'
        except OSError:
            return 'not readable'
        return 'not readable'

    @classmethod
    def load(cls: type[SettingsT], config_file: Path) -> 'Settings':
        cp = ConfigParser()
        config_file_loaded = bool(cp.read(config_file))
        config_file_error = '' if config_file_loaded else cls._config_file_error(config_file)

        # Records where each value was resolved from, keyed by config path.
        value_sources: dict[str, str] = {}

        def _origin(section: str, key: str) -> str:
            # has_option() also matches values inherited from the [DEFAULT]
            # section; report the real origin so the hint points users at
            # the right place in their config file.
            return 'DEFAULT' if key in cp.defaults() else section

        def _get(
                cp: ConfigParser,
                path: str,
                envvar: str,
                default: Optional[str] = '') -> str:
            section, key = path.split('/', 1)
            # first attempt to read environment variable
            env = os.environ.get(envvar, None) if envvar else None
            # then attempt to use the value from config file, use fallback value otherwise
            if env:
                value_sources[path] = f'environment variable ${envvar}'
                return env
            if cp.has_option(section, key):
                value_sources[path] = (
                    f'config file [{_origin(section, key)}] {key}')
                return cp.get(section, key)
            value_sources[path] = 'built-in default'
            return str(default)

        def _secret(
                cp: ConfigParser,
                path: str,
                envvar: str,
                default: str = '') -> Secret:
            """Load a credential, which may be a literal or a ``*_ref``.

            Only the credential fields use this helper, so ``bw://`` or any
            other scheme is never interpreted in a non-secret setting.  A
            reference is stored unresolved and fetched on first use.
            """
            section, key = path.split('/', 1)
            ref_key = f'{key}_ref'

            has_config_value = cp.has_option(section, key)
            has_config_ref = cp.has_option(section, ref_key)
            if has_config_value and has_config_ref:
                raise ValueError(
                    f'{path}: set either "{key}" or "{ref_key}" in '
                    f'[{section}], not both')

            env_value = os.environ.get(envvar) if envvar else None
            env_ref = os.environ.get(f'{envvar}_REF') if envvar else None
            if env_value and env_ref:
                raise ValueError(
                    f'set either ${envvar} or ${envvar}_REF, not both')

            # The environment overrides the config file; within one level a
            # literal value and a reference are mutually exclusive.
            if env_value:
                value_sources[path] = f'environment variable ${envvar}'
                return Secret(env_value, value_sources[path])
            if env_ref:
                value_sources[path] = (
                    f'environment variable ${envvar}_REF -> {env_ref}')
                return Secret(env_ref, value_sources[path], _RESOLVER)
            if has_config_value:
                value_sources[path] = (
                    f'config file [{_origin(section, key)}] {key}')
                return Secret(cp.get(section, key), value_sources[path])
            if has_config_ref:
                ref = cp.get(section, ref_key)
                value_sources[path] = (
                    f'config file [{_origin(section, ref_key)}] '
                    f'{ref_key} -> {ref}')
                return Secret(ref, value_sources[path], _RESOLVER)
            value_sources[path] = 'built-in default'
            return Secret(str(default), 'built-in default')

        def _str_to_bool(value: str) -> bool:
            return value.strip().lower() in ['1', 'true']

        return Settings(
            newa_statedir_topdir=_get(
                cp,
                'newa/statedir_topdir',
                'NEWA_STATEDIR_TOPDIR'),
            newa_clear_on_subcommand=_str_to_bool(
                _get(
                    cp,
                    'newa/clear_on_subcommand',
                    'NEWA_CLEAR_ON_SUBCOMMAND')),
            newa_color_config=_get(
                cp,
                'newa/color_config',
                'NEWA_COLOR_CONFIG'),
            et_url=_get(
                cp,
                'erratatool/url',
                'NEWA_ET_URL').rstrip('/'),
            et_enable_comments=_str_to_bool(
                _get(
                    cp,
                    'erratatool/enable_comments',
                    'NEWA_ET_ENABLE_COMMENTS')),
            et_deduplicate_releases=_str_to_bool(
                _get(
                    cp,
                    'erratatool/deduplicate_releases',
                    'NEWA_ET_DEDUPLICATE_RELEASES',
                    default='1')),
            rog_enable_comments=_str_to_bool(
                _get(
                    cp,
                    'rog/enable_comments',
                    'NEWA_ROG_ENABLE_COMMENTS')),
            jira_enable_comments=_str_to_bool(
                _get(
                    cp,
                    'jira/enable_comments',
                    'NEWA_JIRA_ENABLE_COMMENTS',
                    '1')),
            rp_url=_get(
                cp,
                'reportportal/url',
                'NEWA_REPORTPORTAL_URL').rstrip('/'),
            rp_token=_secret(
                cp,
                'reportportal/token',
                'NEWA_REPORTPORTAL_TOKEN'),
            rp_project=_get(
                cp,
                'reportportal/project',
                'NEWA_REPORTPORTAL_PROJECT'),
            rp_test_param_filter=_get(
                cp,
                'reportportal/test_param_filter',
                'NEWA_REPORTPORTAL_TEST_PARAM_FILTER'),
            rp_launch_descr_chars_limit=_get(
                cp,
                'reportportal/launch_descr_chars_limit',
                'NEWA_REPORTPORTAL_LAUNCH_DESCR_CHARS_LIMIT'),
            jira_project=_get(
                cp,
                'jira/project',
                'NEWA_JIRA_PROJECT'),
            jira_url=_get(
                cp,
                'jira/url',
                'NEWA_JIRA_URL').rstrip('/'),
            jira_token=_secret(
                cp,
                'jira/token',
                'NEWA_JIRA_TOKEN'),
            jira_email=_secret(
                cp,
                'jira/email',
                'NEWA_JIRA_EMAIL'),
            tf_token=_secret(
                cp,
                'testingfarm/token',
                'TESTING_FARM_API_TOKEN'),
            tf_recheck_delay=_get(
                cp,
                'testingfarm/recheck_delay',
                'NEWA_TF_RECHECK_DELAY',
                "60"),
            rog_token=_secret(
                cp,
                'rog/token',
                'NEWA_ROG_TOKEN'),
            ai_api_url=_get(
                cp,
                'ai/api_url',
                'NEWA_AI_API_URL').rstrip('/'),
            ai_api_token=_secret(
                cp,
                'ai/api_token',
                'NEWA_AI_API_TOKEN'),
            ai_api_model=_get(
                cp,
                'ai/api_model',
                'NEWA_AI_API_MODEL',
                'gemini-2.0-flash-exp'),
            ai_system_prompt=_get(
                cp,
                'ai/system_prompt',
                'NEWA_AI_SYSTEM_PROMPT'),
            ai_oauth2_client_secret_file=_get(
                cp,
                'ai/oauth2_client_secret_file',
                'NEWA_AI_OAUTH2_CLIENT_SECRET_FILE'),
            ai_oauth2_scopes=_get(
                cp,
                'ai/oauth2_scopes',
                'NEWA_AI_OAUTH2_SCOPES'),
            ai_oauth2_token_file=_get(
                cp,
                'ai/oauth2_token_file',
                'NEWA_AI_OAUTH2_TOKEN_FILE'),
            value_sources=value_sources,
            config_file=config_file,
            config_file_loaded=config_file_loaded,
            config_file_error=config_file_error,
            )


@define
class CLIContext:  # type: ignore[no-untyped-def]
    """State information about one Newa pipeline invocation."""

    logger: logging.Logger
    settings: Settings
    # Path to directory with state files
    state_dirpath: Path
    cli_environment: RecipeEnvironment = field(factory=dict)
    cli_context: RecipeContext = field(factory=dict)
    timestamp: str = ''
    continue_execution: bool = False
    no_wait: bool = False
    rp_purge: bool = False
    restart_request: list[str] = field(factory=list)
    restart_result: list[RequestResult] = field(factory=list,  # type: ignore[var-annotated]
                                                converter=lambda results: [
                                                    (r if isinstance(r, RequestResult)
                                                     else RequestResult(r))
                                                    for r in results])
    new_state_dir: bool = False
    state_dir_explicit: bool = False
    prev_state_dirpath: Optional[Path] = None
    force: bool = False
    no_comments: bool = False
    description: str = ''
    action_id_filter_pattern: Optional[Pattern[str]] = None
    issue_id_filter_pattern: Optional[Pattern[str]] = None
    event_filter_pattern: Optional[EventFilter] = None
    action_tag_filter_pattern: Optional['TagFilter'] = None
    # Jira IDs already fully reported by `execute` (when chained with `report`),
    # so that the subsequent `report` command does not report them again.
    reported_jira_ids: set[str] = field(factory=set)
    # Name of the currently running subcommand (used in log messages)
    current_command: str = ''

    # Jira connection instance (lazy initialized)
    jira_connection: Optional['JiraConnection'] = field(default=None, init=False, repr=False)

    def should_filter_job(self, job: 'ArtifactJob') -> bool:
        """Check if job should be filtered based on event filter pattern.

        Args:
            job: The job to check (ArtifactJob or any subclass like JiraJob,
                ScheduleJob, ExecuteJob)

        Returns:
            True if the job should be filtered out (skipped), False if it should be processed.
        """
        if not self.event_filter_pattern:
            return False
        from newa.cli.event_helpers import should_filter_by_event
        return should_filter_by_event(self.event_filter_pattern, job, self.logger)

    def enter_command(self, command: str) -> None:
        self.current_command = command
        self.logger.handlers[0].formatter = logging.Formatter(
            f'[%(asctime)s] [{command.ljust(8, " ")}] %(message)s',
            )

    @contextlib.contextmanager
    def command_scope(self, command: str) -> Iterator[None]:
        """Temporarily log as ``command``, then restore the current command label."""
        previous = self.current_command
        self.enter_command(command)
        try:
            yield
        finally:
            self.enter_command(previous)

    def load_initial_erratum(self, filepath: Path) -> InitialErratum:
        erratum = InitialErratum.from_yaml_file(filepath)

        self.logger.info(f'Discovered initial erratum {erratum.event.short_id} in {filepath}')

        return erratum

    def load_initial_errata(
            self,
            filename_prefix: str = INIT_FILE_PREFIX) -> Iterator[InitialErratum]:
        for child in self.state_dirpath.iterdir():
            if not child.name.startswith(filename_prefix):
                continue

            yield self.load_initial_erratum(child.resolve())

    def load_artifact_job(self, filepath: Path) -> 'ArtifactJob':
        from newa.models.jobs import ArtifactJob
        job = ArtifactJob.from_yaml_file(filepath)

        self.logger.debug(f'Discovered event job {job.id} in {filepath}')

        return job

    def load_artifact_jobs(
            self,
            filename_prefix: str = EVENT_FILE_PREFIX,
            filter_events: bool = False) -> Iterator['ArtifactJob']:
        for child in self.state_dirpath.iterdir():
            if not child.name.startswith(filename_prefix):
                continue

            job = self.load_artifact_job(child.resolve())
            if filter_events and self.should_filter_job(job):
                continue
            self.logger.info(f'Processing event job {job.id} from {child.resolve()}')
            yield job

    def load_jira_job(self, filepath: Path) -> 'JiraJob':
        from newa.models.jobs import JiraJob
        job = JiraJob.from_yaml_file(filepath)

        self.logger.debug(f'Discovered jira job {job.id} in {filepath}')

        return job

    def load_jira_jobs(
            self,
            filename_prefix: str = JIRA_FILE_PREFIX,
            filter_actions: bool = False) -> Iterator['JiraJob']:
        for child in self.state_dirpath.iterdir():
            if not child.name.startswith(filename_prefix):
                continue

            job = self.load_jira_job(child.resolve())
            if filter_actions:
                if self._should_filter_by_action_id(job.jira.action_id):
                    continue
                if self._should_filter_by_issue_id(job.jira.id):
                    continue
                if self._should_filter_by_action_tags(job.jira.action_tags):
                    continue
                if self.should_filter_job(job):
                    continue
            self.logger.info(f'Processing jira job {job.id} from {child.resolve()}')
            yield job

    def load_schedule_job(self, filepath: Path) -> 'ScheduleJob':
        from newa.models.jobs import ScheduleJob
        job = ScheduleJob.from_yaml_file(filepath)

        self.logger.debug(f'Discovered schedule job {job.id} in {filepath}')

        return job

    def load_schedule_jobs(
            self,
            filename_prefix: str = SCHEDULE_FILE_PREFIX,
            filter_actions: bool = False) -> Iterator['ScheduleJob']:
        for child in self.state_dirpath.iterdir():
            if not child.name.startswith(filename_prefix):
                continue

            job = self.load_schedule_job(child.resolve())
            if filter_actions:
                if self._should_filter_by_action_id(job.jira.action_id):
                    continue
                if self._should_filter_by_issue_id(job.jira.id):
                    continue
                if self._should_filter_by_action_tags(job.jira.action_tags):
                    continue
                if self.should_filter_job(job):
                    continue
            self.logger.info(f'Processing schedule job {job.id} from {child.resolve()}')
            yield job

    def load_execute_job(self, filepath: Path) -> 'ExecuteJob':
        from newa.models.jobs import ExecuteJob
        job = ExecuteJob.from_yaml_file(filepath)

        self.logger.debug(f'Discovered execute job {job.id} in {filepath}')

        return job

    def load_execute_jobs(
            self,
            filename_prefix: str = EXECUTE_FILE_PREFIX,
            filter_actions: bool = False) -> Iterator['ExecuteJob']:
        for child in self.state_dirpath.iterdir():
            if not child.name.startswith(filename_prefix):
                continue

            job = self.load_execute_job(child.resolve())
            if filter_actions:
                if self._should_filter_by_action_id(job.jira.action_id):
                    continue
                if self._should_filter_by_issue_id(job.jira.id):
                    continue
                if self._should_filter_by_action_tags(job.jira.action_tags):
                    continue
                if self.should_filter_job(job):
                    continue
            self.logger.info(f'Processing execute job {job.id} from {child.resolve()}')
            yield job

    def get_artifact_job_filepath(
            self,
            job: 'ArtifactJob',
            filename_prefix: str = EVENT_FILE_PREFIX) -> Path:
        return self.state_dirpath / \
            f'{filename_prefix}{job.event.short_id}-{job.short_id}.yaml'

    def get_jira_job_filepath(self, job: 'JiraJob', filename_prefix: str = JIRA_FILE_PREFIX) -> Path:  # noqa: E501
        return self.state_dirpath / \
            f'{filename_prefix}{job.event.short_id}-{job.short_id}-{job.jira.id}.yaml'

    def get_schedule_job_file_prefix(
            self,
            job: 'JiraJob',
            filename_prefix: str = SCHEDULE_FILE_PREFIX) -> str:
        return f'{filename_prefix}{job.event.short_id}-{job.short_id}-{job.jira.id}-'

    def get_schedule_job_filepath(
            self,
            job: 'ScheduleJob',
            filename_prefix: str = SCHEDULE_FILE_PREFIX) -> Path:
        return self.state_dirpath / \
            f'{self.get_schedule_job_file_prefix(job)}{job.request.id}.yaml'

    def get_execute_job_filepath(
            self,
            job: 'ExecuteJob',
            filename_prefix: str = EXECUTE_FILE_PREFIX) -> Path:
        return self.state_dirpath / \
            f'{filename_prefix}{job.event.short_id}-{job.short_id}-{job.jira.id}-{job.request.id}.yaml'

    def save_artifact_job(
            self,
            job: 'ArtifactJob',
            filename_prefix: str = EVENT_FILE_PREFIX) -> None:
        filepath = self.get_artifact_job_filepath(job, filename_prefix)
        job.to_yaml_file(filepath)
        self.logger.info(f'Artifact job {job.id} written to {filepath}')

    def save_artifact_jobs(
            self,
            jobs: Iterable['ArtifactJob'],
            filename_prefix: str = EVENT_FILE_PREFIX) -> None:
        for job in jobs:
            self.save_artifact_job(job, filename_prefix)

    def save_jira_job(self, job: 'JiraJob', filename_prefix: str = JIRA_FILE_PREFIX) -> None:
        filepath = self.get_jira_job_filepath(job, filename_prefix)
        job.to_yaml_file(filepath)
        self.logger.info(f'Jira job {job.id} written to {filepath}')

    def save_schedule_job(
            self,
            job: 'ScheduleJob',
            filename_prefix: str = SCHEDULE_FILE_PREFIX) -> None:
        filepath = self.get_schedule_job_filepath(job, filename_prefix)
        job.to_yaml_file(filepath)
        self.logger.info(f'Schedule job {job.id} written to {filepath}')

    def save_execute_job(
            self,
            job: 'ExecuteJob',
            filename_prefix: str = EXECUTE_FILE_PREFIX) -> None:
        filepath = self.get_execute_job_filepath(job, filename_prefix)
        job.to_yaml_file(filepath)
        self.logger.info(f'Execute job {job.id} written to {filepath}')

    def remove_job_files(self, filename_prefix: str) -> None:
        for filepath in self.state_dirpath.glob(f'{filename_prefix}*'):
            self.logger.debug(f'Removing existing file {filepath}')
            filepath.unlink()

    def _should_filter_by_action_id(
            self,
            action_id: Optional[str]) -> bool:
        """Check if job should be filtered out based on action_id pattern.

        Returns True if the job should be skipped, False if it should be processed.
        """
        if not self.action_id_filter_pattern:
            return False

        if not action_id or not self.action_id_filter_pattern.fullmatch(action_id):
            self.logger.debug(
                f"Skipping action {action_id} as it doesn't match "
                "the --action-id-filter regular expression.")
            return True

        self.logger.debug(
            f"Action {action_id} matches the --action-id-filter "
            "regular expression.")
        return False

    def _should_filter_by_issue_id(
            self,
            issue_id: Optional[str]) -> bool:
        """Check if job should be filtered out based on issue_id pattern.

        Returns True if the job should be skipped, False if it should be processed.
        """
        if not self.issue_id_filter_pattern:
            return False

        if not issue_id or not self.issue_id_filter_pattern.fullmatch(issue_id):
            self.logger.debug(
                f"Skipping issue {issue_id} as it doesn't match "
                "the --issue-id-filter regular expression.")
            return True

        self.logger.debug(
            f"Issue {issue_id} matches the --issue-id-filter "
            "regular expression.")
        return False

    def _should_filter_by_action_tags(
            self,
            action_tags: Optional[list[str]]) -> bool:
        """Check if job should be filtered out based on action_tags filter.

        Returns True if the job should be skipped, False if it should be processed.
        """
        if not self.action_tag_filter_pattern:
            return False

        from newa.cli.filter_helpers import should_filter_by_action_tags

        # Use shared helper for the actual filtering logic
        should_filter = should_filter_by_action_tags(action_tags, self.action_tag_filter_pattern)

        if should_filter:
            if not action_tags:
                self.logger.debug(
                    "Skipping action with no tags as --action-tag-filter is specified.")
            else:
                self.logger.debug(
                    f"Skipping action with tags {action_tags} as they don't match "
                    "the --action-tag-filter expression.")
        else:
            # Action matches - log at debug level
            self.logger.debug(
                f"Action tags {action_tags} match the --action-tag-filter expression.")

        return should_filter

    def skip_action(self,
                    action_id: Optional[str],
                    filtered_id_list: Optional[list[str]] = None) -> bool:
        """Check if action should be skipped based on filtered list.

        Args:
            action_id: The action ID to check
            filtered_id_list: List of action IDs that should be processed (not skipped)

        Returns:
            True if action should be skipped, False if it should be processed
        """
        if filtered_id_list is None:
            return False
        if action_id and action_id in filtered_id_list:
            self.logger.debug(f"Action {action_id} matches the user provided filter.")
            return False
        self.logger.debug(
            f"Skipping action {action_id} as it doesn't match the user provided filter.")
        return True

    def get_jira_connection(self) -> 'JiraConnection':
        """
        Get or create Jira connection with lazy initialization.

        Returns:
            JiraConnection: The initialized Jira connection

        Raises:
            Exception: If Jira is not configured or connection fails
        """
        if self.jira_connection is None:
            # Import here to avoid circular dependency
            from newa.services.jira_connection import JiraConnection

            if not self.settings.jira_url:
                raise Exception('Jira URL is not configured!')
            if not self.settings.jira_token:
                raise Exception('Jira token is not configured!')

            self.jira_connection = JiraConnection(
                url=self.settings.jira_url,
                token=self.settings.jira_token,
                email=self.settings.jira_email if self.settings.jira_email else None,
                )

        return self.jira_connection
