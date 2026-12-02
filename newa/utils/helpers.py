"""Helper utility functions."""

import os
import re
import time
import urllib.parse

# common sleep times to avoid too frequent Jira API requests
SHORT_SLEEP = 1


def short_sleep() -> None:
    time.sleep(SHORT_SLEEP)


def no_tls_verify() -> bool:
    """
    Check whether TLS certificate verification should be disabled.

    Controlled by the NEWA_TLS_NO_VERIFY environment variable: setting it
    to '1', 'true', 'yes' or 'on' (case-insensitive) disables certificate
    verification for all HTTPS requests newa makes. Intended for debugging
    against instances with self-signed or broken certificates.
    """
    return os.environ.get('NEWA_TLS_NO_VERIFY', '').strip().lower() in ('1', 'true', 'yes', 'on')


def get_url_basename(url: str) -> str:
    return os.path.basename(urllib.parse.urlparse(url).path)


def els_release_check(release: str) -> bool:
    """Returns True if the release is ELS release"""
    if '.Z.MAIN' in release:
        return False
    return bool(re.search(r'(RHEL-7-ELS|\.Z\..*(AUS|TUS|E.S))', release))
