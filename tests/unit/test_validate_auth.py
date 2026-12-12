from unittest import mock

from click.testing import CliRunner

from newa.cli.commands import validate_auth_cmd
from newa.models.settings import Settings


def _patch_tests(monkeypatch):
    """Replace every service test with a tracked stub returning success.

    Returns a dict mapping the config-section name to the stub so callers can
    assert which integrations were actually validated.
    """
    stubs = {}
    for section, _name, func in validate_auth_cmd.TESTS:
        stub = mock.MagicMock(return_value=(True, "ok", "http://example", "stub"))
        stubs[section] = stub
        monkeypatch.setattr(validate_auth_cmd, func.__name__, stub)
    # TESTS holds references to the original functions, so rebuild it to use
    # the stubs installed above.
    monkeypatch.setattr(
        validate_auth_cmd,
        'TESTS',
        [
            (section, name, stubs[section])
            for section, name, _func in validate_auth_cmd.TESTS
            ],
        )
    return stubs


def _run(args):
    runner = CliRunner()
    obj = mock.MagicMock()
    obj.settings.config_file = None
    return runner.invoke(validate_auth_cmd.cmd_validate_auth, args, obj=obj)


def test_no_flags_checks_all(monkeypatch):
    stubs = _patch_tests(monkeypatch)
    result = _run([])
    assert result.exit_code == 0
    for section, stub in stubs.items():
        assert stub.called, f"{section} should have been checked"


def test_skip_selected_integrations(monkeypatch):
    stubs = _patch_tests(monkeypatch)
    result = _run(['--no-jira', '--no-rog'])
    assert result.exit_code == 0
    assert not stubs['jira'].called
    assert not stubs['rog'].called
    assert stubs['erratatool'].called
    assert stubs['reportportal'].called
    assert stubs['testingfarm'].called


def test_skip_all_integrations_errors(monkeypatch):
    stubs = _patch_tests(monkeypatch)
    result = _run([
        '--no-erratatool', '--no-jira', '--no-reportportal',
        '--no-testingfarm', '--no-rog',
        ])
    assert result.exit_code != 0
    assert "nothing to validate" in result.output
    for stub in stubs.values():
        assert not stub.called


def test_prints_configuration_file(monkeypatch):
    _patch_tests(monkeypatch)
    obj = mock.MagicMock()
    obj.settings.config_file = None
    obj.settings.describe_config_file.return_value = "/home/user/.newa"
    result = CliRunner().invoke(validate_auth_cmd.cmd_validate_auth, [], obj=obj)
    assert result.exit_code == 0
    assert "Configuration file: /home/user/.newa\n" in result.output
    assert "File permissions:" not in result.output


def test_private_config_permissions_do_not_warn(monkeypatch, tmp_path):
    _patch_tests(monkeypatch)
    config = tmp_path / 'newa.conf'
    config.write_text('')
    obj = mock.MagicMock()
    for mode in (0o600, 0o400):
        config.chmod(mode)
        obj.settings = Settings.load(config)
        result = CliRunner().invoke(validate_auth_cmd.cmd_validate_auth, [], obj=obj)
        assert result.exit_code == 0, result.output
        assert 'Configuration file permissions:   ✓ OK' in result.output
        assert 'WARN' not in result.output


def test_config_permission_warnings(monkeypatch, tmp_path):
    _patch_tests(monkeypatch)
    config = tmp_path / 'newa.conf'
    config.write_text('')
    obj = mock.MagicMock()
    for mode in (0o640, 0o604, 0o644, 0o620, 0o602):
        config.chmod(mode)
        obj.settings = Settings.load(config)
        result = CliRunner().invoke(validate_auth_cmd.cmd_validate_auth, [], obj=obj)
        assert result.exit_code == 0, result.output
        assert f'Configuration file: {config}' in result.output
        access = 'write' if mode in (0o620, 0o602) else 'read'
        expected_warning = (
            f'Configuration file permissions:   ⚠ WARN  mode {mode:04o} '
            f'permits group/other {access}; consider chmod 600')
        assert expected_warning in result.output
        assert result.output.index('⚠ WARN') < result.output.index('Testing Errata Tool...')

    monkeypatch.setattr(validate_auth_cmd.os, 'getuid', lambda: config.stat().st_uid + 1)
    result = CliRunner().invoke(validate_auth_cmd.cmd_validate_auth, [], obj=obj)
    assert result.exit_code == 0, result.output
    assert '⚠ WARN  owned by uid' in result.output

    config.unlink()
    result = CliRunner().invoke(validate_auth_cmd.cmd_validate_auth, [], obj=obj)
    assert result.exit_code == 0, result.output
    assert '⚠ WARN  could not check permissions:' in result.output
