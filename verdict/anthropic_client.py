# OpenAI-backed forced tool calls. The module name is retained for existing imports.
import json

import httpx

from .agentops_runtime import record_usage
from .config import settings


def llm_enabled() -> bool:
    return bool(settings().openai_api_key)


def tool_call(system: str, user: str, tool: dict, max_tokens: int = 1024) -> dict | None:
    config = settings()
    function = {"name": tool["name"], "description": tool.get("description", ""), "parameters": tool["input_schema"]}
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    payload = {"model": config.openai_model, "temperature": 0, "max_tokens": max_tokens}
    payload.update(messages=messages, tools=[{"type": "function", "function": function}])
    payload.update(tool_choice={"type": "function", "function": {"name": tool["name"]}}, parallel_tool_calls=False)
    headers = {"Authorization": f"Bearer {config.openai_api_key}"}
    response = httpx.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=60.0)
    response.raise_for_status()
    body = response.json()
    record_usage(config.openai_model, body.get("usage") or {})
    calls = body["choices"][0]["message"].get("tool_calls") or []
    if not calls or calls[0].get("function", {}).get("name") != tool["name"]:
        return None
    result = json.loads(calls[0]["function"]["arguments"])
    return result if isinstance(result, dict) else None
    