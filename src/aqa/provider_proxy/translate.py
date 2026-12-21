"""Anthropic Messages 与 OpenAI Chat Completions 的消息和工具格式转换。"""

import json
from uuid import uuid4


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def protocol_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:24]}"


def _string(value) -> str:
    if isinstance(value, str):
        return value
    return compact(value) if value is not None else ""


def _image(block: dict) -> dict | None:
    src = block.get("source") or {}
    if src.get("type") == "base64" and src.get("media_type") and isinstance(src.get("data"), str):
        url = f"data:{src['media_type']};base64,{src['data']}"
    elif src.get("type") == "url" and src.get("url"):
        url = src["url"]
    else:
        return None
    return {"type": "image_url", "image_url": {"url": url}}


def _tool_result(block: dict, vision: bool, images: list) -> dict:
    content = block.get("content")
    text = []
    before = len(images)
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, dict) and part.get("type") == "image":
            if not vision:
                text.append(
                    "[image omitted in tool result: 当前主模型未开启 supports_vision，"
                    "请调用 mcp__aqa__inspect_image 查看或比对该图片]"
                )
            elif image := _image(part):
                images.append(image)
            else:
                text.append("[image omitted in tool result]")
        elif isinstance(part, dict) and part.get("type") == "text":
            text.append(part["text"])
        else:
            text.append(_string(part))
    body = "\n".join(text)
    if len(images) > before and not body.strip():
        body = "[image attached in following user message]"
    if block.get("is_error"):
        body = "[tool_error] " + body
    return {"role": "tool", "tool_call_id": block.get("tool_use_id", ""), "content": body}


def _user(blocks: list, vision: bool) -> list:
    results, images, parts = [], [], []
    for block in blocks:
        kind = block.get("type")
        if kind == "tool_result":
            results.append(_tool_result(block, vision, images))
        elif kind == "text":
            parts.append({"type": "text", "text": block["text"]})
        elif kind == "image" and (image := _image(block)):
            parts.append(image)
    # 一次回复所有工具，再把工具图片和用户正文放入同一条消息。
    if images:
        parts = [{"type": "text", "text": "Tool result image(s):"}, *images, *parts]
    if parts:
        content = "\n".join(p["text"] for p in parts) if all("text" in p for p in parts) else parts
        results.append({"role": "user", "content": content})
    return results


def _assistant(blocks: list) -> dict:
    reasoning, text, calls = [], [], []
    for block in blocks:
        kind = block.get("type")
        if kind == "thinking" and block.get("thinking"):
            reasoning.append(block["thinking"])
        elif kind == "text":
            text.append(block["text"])
        elif kind == "tool_use":
            args = block.get("input")
            calls.append(
                {
                    "id": block.get("id") or protocol_id("toolu"),
                    "type": "function",
                    "function": {
                        "name": block.get("name", "unknown_tool"),
                        "arguments": _string({} if args is None else args),
                    },
                }
            )
    message = {"role": "assistant", "content": "".join(text)}
    if reasoning:
        message["reasoning_content"] = "\n".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    return message


def _schema(value):
    if isinstance(value, list):
        return [_schema(v) for v in value]
    if isinstance(value, dict):
        return {
            k: _schema(v) for k, v in value.items() if k not in {"$schema", "$id", "additional_properties"}
        }
    return value


def to_chat(body: dict, model: str, vision: bool) -> dict:
    messages = []
    system = body.get("system") or ""
    if isinstance(system, list):
        parts = [p if isinstance(p, str) else p.get("text") for p in system]
        system = "\n\n".join(filter(None, parts))
    if system.strip():
        messages.append({"role": "system", "content": system.strip()})
    for item in body.get("messages", []):
        content = item.get("content")
        role = "assistant" if item.get("role") == "assistant" else "user"
        if not isinstance(content, list):
            messages.append({"role": role, "content": _string(content)})
        elif role == "assistant":
            messages.append(_assistant(content))
        else:
            messages.extend(_user(content, vision))

    result = {"model": model, "messages": messages, "stream": body.get("stream") is True}
    if result["stream"]:
        result["stream_options"] = {"include_usage": True}
    for name in ("temperature", "top_p", "max_tokens"):
        if type(value := body.get(name)) in (int, float):
            result[name] = max(1, int(value + 0.5)) if name == "max_tokens" else value
    if stops := [s for s in body.get("stop_sequences") or [] if isinstance(s, str) and s]:
        result["stop"] = stops

    tools = []
    for tool in body.get("tools") or []:
        if not (name := tool.get("name", "").strip()):
            continue
        schema = tool.get("input_schema")
        params = _schema(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
        function = {"name": name, "parameters": params}
        if isinstance(tool.get("description"), str):
            function["description"] = tool["description"]
        tools.append({"type": "function", "function": function})
    if tools:
        result["tools"] = tools
        choice = body.get("tool_choice") or {}
        kind = choice.get("type")
        if kind in ("any", "auto", "none"):
            result["tool_choice"] = "required" if kind == "any" else kind
        elif kind == "tool" and choice.get("name"):
            result["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
    return result


def stop_reason(reason: str | None, tools: bool) -> str:
    if reason == "length":
        return "max_tokens"
    return "tool_use" if tools or reason in ("tool_calls", "function_call") else "end_turn"


def _arguments(raw) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        return raw if isinstance(raw, dict) else {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {"raw": raw}
    return value if isinstance(value, dict) else {"value": value}


def message(model: str, usage: dict, data: dict | None = None) -> dict:
    """流式 message_start 与完整 JSON 共用消息结构。"""
    result = {
        "id": (data or {}).get("id") or protocol_id("msg"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    if data is None:
        return result
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    if reasoning := msg.get("reasoning_content") or msg.get("reasoning"):
        result["content"].append({"type": "thinking", "thinking": reasoning})
    if text := msg.get("content"):
        result["content"].append({"type": "text", "text": text})
    calls = msg.get("tool_calls") or []
    for call in calls:
        fn = call.get("function") or {}
        result["content"].append(
            {
                "type": "tool_use",
                "id": call.get("id") or protocol_id("toolu"),
                "name": fn.get("name", "unknown_tool"),
                "input": _arguments(fn.get("arguments")),
            }
        )
    result["stop_reason"] = stop_reason(choice.get("finish_reason"), bool(calls))
    return result
