"""Tests for Settings loading and value provenance tracking."""

from pathlib import Path

import pytest

from newa.models.settings import Settings

CONFIG = """\
[testingfarm]
token = token-from-file

[jira]
url = https://jira.example.com
token = jira-token-from-file
"""


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "newa.conf"
    path.write_text(CONFIG)
    return path


def test_config_file_value_and_source(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TESTING_FARM_API_TOKEN", raising=False)
    settings = Settings.load(config_file)
    assert settings.tf_token == "token-from-file"
    assert settings.describe_source("testingfarm/token") == "config file [testingfarm] token"


def test_env_var_overrides_config_file(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TESTING_FARM_API_TOKEN", "token-from-env")
    settings = Settings.load(config_file)
    assert settings.tf_token == "token-from-env"
    assert settings.describe_source("testingfarm/token") == (
        "environment variable $TESTING_FARM_API_TOKEN"
        )


def test_empty_env_var_falls_back_to_config(
        config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # An empty environment variable must not shadow the config file value.
    monkeypatch.setenv("TESTING_FARM_API_TOKEN", "")
    settings = Settings.load(config_file)
    assert settings.tf_token == "token-from-file"
    assert settings.describe_source("testingfarm/token") == "config file [testingfarm] token"


def test_built_in_default_source(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEWA_ROG_TOKEN", raising=False)
    settings = Settings.load(config_file)
    # rog/token is neither in the env nor the config file above.
    assert settings.rog_token == ""
    assert settings.describe_source("rog/token") == "built-in default"


def test_default_section_inheritance_source(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A value inherited from [DEFAULT] must be reported as [DEFAULT], not as
    # the service section (ConfigParser.has_option matches inherited defaults).
    monkeypatch.delenv("TESTING_FARM_API_TOKEN", raising=False)
    path = tmp_path / "newa.conf"
    path.write_text("[DEFAULT]\ntoken = shared-token\n[testingfarm]\n")
    settings = Settings.load(path)
    assert settings.tf_token == "shared-token"
    assert settings.describe_source("testingfarm/token") == "config file [DEFAULT] token"


def test_describe_source_unknown_path_defaults() -> None:
    # A directly-constructed Settings has no recorded provenance.
    assert Settings().describe_source("testingfarm/token") == "built-in default"


def test_config_file_is_recorded(config_file: Path) -> None:
    settings = Settings.load(config_file)
    assert settings.config_file == config_file
    assert settings.config_file_loaded
    assert settings.describe_config_file() == str(config_file)


def test_missing_config_file_is_reported(tmp_path: Path) -> None:
    missing = tmp_path / "missing.conf"
    settings = Settings.load(missing)
    assert settings.config_file == missing
    assert not settings.config_file_loaded
    assert settings.describe_config_file() == f"{missing} (not found, ignored)"


def test_settings_without_config_file() -> None:
    assert Settings().describe_config_file() == "none"


def test_config_file_status_is_recorded_at_load_time(tmp_path: Path) -> None:
    # A file created after loading must not change the reported status.
    missing = tmp_path / "late.conf"
    settings = Settings.load(missing)
    missing.write_text(CONFIG)
    assert settings.describe_config_file() == f"{missing} (not found, ignored)"


def test_unreadable_config_file_is_reported(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "unreadable.conf"
    path.write_text(CONFIG)
    # Simulate an unreadable file without relying on permissions (tests may run as root).

    def _raise_open(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("builtins.open", _raise_open)
    settings = Settings.load(path)
    assert settings.describe_config_file() == f"{path} (not readable, ignored)"


def test_inaccessible_config_file_is_reported_not_readable(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A non-searchable parent directory makes stat() raise PermissionError,
    # which must be reported rather than propagated.
    path = tmp_path / "locked" / "newa.conf"

    def _raise(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("builtins.open", _raise)
    monkeypatch.setattr(Path, "stat", _raise)
    settings = Settings.load(path)
    assert settings.describe_config_file() == f"{path} (not readable, ignored)"
