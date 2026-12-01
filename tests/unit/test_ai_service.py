"""Unit tests for the AI service."""

from typing import Any
from unittest.mock import patch

from newa.services.ai_service import AIService


@patch('newa.services.ai_service.requests.post')
def test_query_ai_model_anthropic(post: Any) -> None:
    """Anthropic Messages API gateways get x-api-key auth and Anthropic payload."""
    response = post.return_value
    response.json.return_value = {'content': [{'text': 'the summary'}]}

    service = AIService(
        api_url='https://api.enmaas.devshift.net/v1/messages',
        api_token='secret-key',
        model='rits/zai-org/glm-5-3')

    result = service.query_ai_model('user message', 'system prompt')

    assert result == 'the summary'

    url = post.call_args.args[0]
    headers = post.call_args.kwargs['headers']
    payload = post.call_args.kwargs['json']

    assert url == 'https://api.enmaas.devshift.net/v1/messages'
    assert headers['x-api-key'] == 'secret-key'
    assert headers['anthropic-version'] == '2023-06-01'
    assert 'Authorization' not in headers
    assert payload['model'] == 'rits/zai-org/glm-5-3'
    assert payload['max_tokens'] == 4096
    assert payload['system'] == 'system prompt'
    assert payload['messages'] == [{'role': 'user', 'content': 'user message'}]


@patch('newa.services.ai_service.requests.post')
def test_query_ai_model_openai(post: Any) -> None:
    """Non-Gemini, non-Vertex, non-Anthropic URLs use the OpenAI format."""
    response = post.return_value
    response.json.return_value = {'choices': [{'message': {'content': 'ok'}}]}

    service = AIService(
        api_url='https://example.com/v1/chat/completions',
        api_token='secret-key',
        model='some-model')

    result = service.query_ai_model('user message', 'system prompt')

    assert result == 'ok'

    headers = post.call_args.kwargs['headers']
    payload = post.call_args.kwargs['json']

    assert headers['Authorization'] == 'Bearer secret-key'
    assert payload['messages'] == [
        {'role': 'system', 'content': 'system prompt'},
        {'role': 'user', 'content': 'user message'},
        ]
