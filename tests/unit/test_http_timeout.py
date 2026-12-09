# Copyright Redis Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied. See the License for the specific language governing
# permissions and limitations under the License.

"""Tests for HTTP request timeouts."""

from typing import Any
from unittest.mock import call, patch

import pytest
import requests

from newa.services.reportportal_service import ReportPortal
from newa.utils import ResponseContentType
from newa.utils.http import REQUEST_TIMEOUT, get_request, post_request


def create_response(status_code: int = 200, text: str = '{"key": "value"}') -> Any:
    response = requests.models.Response()
    response.status_code = status_code
    response._content = text.encode()
    return response


@patch('newa.utils.http.requests.get')
def test_get_request_timeout(get: Any) -> None:
    """GET requests must use a timeout so unreachable hosts cannot hang forever."""
    get.return_value = create_response()

    get_request(url='http://example.com', response_content=ResponseContentType.JSON)

    # a literal value, not the REQUEST_TIMEOUT constant: the test must fail
    # if the timeout is ever removed or set to None
    assert get.call_args.kwargs['timeout'] == 30
    assert REQUEST_TIMEOUT == 30


@patch('newa.utils.http.requests.post')
def test_post_request_timeout(post: Any) -> None:
    """POST requests must use a timeout so unreachable hosts cannot hang forever."""
    post.return_value = create_response()
    payload: Any = {'key': 'value'}

    post_request(
        url='http://example.com', json=payload, response_content=ResponseContentType.JSON)

    assert post.call_args.kwargs['timeout'] == 30


@patch('newa.utils.http.time.sleep')
@patch('newa.utils.http.requests.get')
def test_get_request_retries_on_timeout(get: Any, sleep: Any) -> None:
    """A connection timeout is a RequestException: it must be retried, then fail loudly."""
    get.side_effect = requests.exceptions.ConnectTimeout('connection timed out')

    with pytest.raises(Exception, match=r'GET request to http://example\.com failed'):
        get_request(
            url='http://example.com',
            attempts=3,
            delay=0,
            response_content=ResponseContentType.JSON)

    assert get.call_count == 3
    assert sleep.call_args_list == [call(0), call(0), call(0)]


@patch('newa.utils.http.time.sleep')
@patch('newa.utils.http.requests.post')
def test_post_request_retries_on_timeout(post: Any, sleep: Any) -> None:
    """A read timeout is a RequestException: it must be retried, then fail loudly."""
    post.side_effect = requests.exceptions.ReadTimeout('read timed out')
    payload: Any = {'key': 'value'}

    with pytest.raises(Exception, match=r'POST request to http://example\.com failed'):
        post_request(
            url='http://example.com',
            json=payload,
            attempts=3,
            delay=0,
            response_content=ResponseContentType.JSON)

    assert post.call_count == 3


@patch('newa.services.reportportal_service.requests.put')
def test_reportportal_put_request_timeout(put: Any) -> None:
    """ReportPortal PUT requests must use a timeout as well."""
    response = create_response()
    response._content = b'{}'
    put.return_value = response

    rp = ReportPortal(url='http://example.com', token='token', project='project')
    rp.put_request('/launch/uuid/finish', json={})

    assert put.call_args.kwargs['timeout'] == 30


@patch('newa.services.reportportal_service.requests.get')
def test_reportportal_get_request_timeout(get: Any) -> None:
    """ReportPortal GET requests must use a timeout as well."""
    get.return_value = create_response()

    rp = ReportPortal(url='http://example.com', token='token', project='project')
    rp.get_request('/launch/uuid/abc')

    assert get.call_args.kwargs['timeout'] == 30
