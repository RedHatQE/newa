"""Tests for the NEWA_TLS_NO_VERIFY environment variable."""

from unittest.mock import patch

from newa.utils.helpers import no_tls_verify
from newa.utils.http import get_request, post_request


def test_no_tls_verify_unset(monkeypatch):
    monkeypatch.delenv('NEWA_TLS_NO_VERIFY', raising=False)
    assert no_tls_verify() is False


def test_no_tls_verify_falsy_values(monkeypatch):
    for value in ('', '0', 'false', 'no', 'off', 'maybe'):
        monkeypatch.setenv('NEWA_TLS_NO_VERIFY', value)
        assert no_tls_verify() is False, value


def test_no_tls_verify_truthy_values(monkeypatch):
    for value in ('1', 'true', 'True', 'YES', 'on', ' On '):
        monkeypatch.setenv('NEWA_TLS_NO_VERIFY', value)
        assert no_tls_verify() is True, value


def test_get_request_verify_follows_env(monkeypatch):
    with patch('newa.utils.http.requests.get') as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = 'hello'

        monkeypatch.delenv('NEWA_TLS_NO_VERIFY', raising=False)
        get_request(url='https://example.com')
        assert mock_get.call_args.kwargs['verify'] is True

        monkeypatch.setenv('NEWA_TLS_NO_VERIFY', '1')
        get_request(url='https://example.com')
        assert mock_get.call_args.kwargs['verify'] is False


def test_post_request_verify_follows_env(monkeypatch):
    with patch('newa.utils.http.requests.post') as mock_post:
        mock_post.return_value.status_code = 200
        mock_post.return_value.text = 'hello'

        monkeypatch.setenv('NEWA_TLS_NO_VERIFY', '1')
        post_request(url='https://example.com', json={})
        assert mock_post.call_args.kwargs['verify'] is False
