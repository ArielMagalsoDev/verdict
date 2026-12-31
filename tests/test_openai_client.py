from types import SimpleNamespace
from unittest.mock import Mock

from verdict import anthropic_client as client


def test_tool_call_translates_and_decodes(monkeypatch):
    settings = SimpleNamespace(openai_api_key="test-key", openai_model="gpt-4.1-mini")
    response = Mock()
    response.json.return_value = {
        "choices": [
            {
                "message": {
                    "tool_calls": [{"function": {"name": "classify", "arguments": '{"score": 3}'}}]
                }
            }
        ]
    }
    post = Mock(return_value=response)
    monkeypatch.setattr(client, "settings", lambda: settings)
    monkeypatch.setattr(client.httpx, "post", post)
    tool = {
        "name": "classify",
        "description": "test",
        "input_schema": {"type": "object", "properties": {"score": {"type": "integer"}}},
    }
    assert client.tool_call("system", "user", tool) == {"score": 3}
    args, kwargs = post.call_args
    assert args[0] == "https://api.openai.com/v1/chat/completions"
    assert kwargs["json"]["tools"][0]["function"]["parameters"] == tool["input_schema"]
    assert kwargs["json"]["tool_choice"] == {"type": "function", "function": {"name": "classify"}}
    assert kwargs["json"]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "user"},
    ]
    response.raise_for_status.assert_called_once()
