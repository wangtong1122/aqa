"""增量解析 SSE。透传和翻译共用同一份用量快照，避免按帧重复计数。"""

import json
import re
from dataclasses import dataclass, field

from .translate import compact, message, protocol_id, stop_reason


def frame(event: str, **fields) -> bytes:
    payload = compact({"type": event, **fields})
    return f"event: {event}\ndata: {payload}\n\n".encode()


def events(buffer: bytearray, chunk: bytes, *, final=False):
    # 按完整事件解码，分片可以落在 UTF-8 字符或 CRLF 中间。
    start = max(0, len(buffer) - 3)
    buffer.extend(chunk)
    pos = 0
    for boundary in re.compile(rb"\r?\n\r?\n").finditer(buffer, start):
        yield _data(buffer[pos : boundary.start()])
        pos = boundary.end()
    del buffer[:pos]
    if final and buffer:
        yield _data(buffer)
        buffer.clear()


def _data(block: bytearray):
    raw = b"\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith(b"data:")).strip()
    if raw == b"[DONE]":
        return "[DONE]"
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return None


@dataclass
class Usage:
    tokens: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})
    complete: bool = False

    def observe(self, data: dict | str):
        if data == "[DONE]":
            self.complete = True
            return
        kind = data.get("type")
        if kind == "message_stop" or any(c.get("finish_reason") for c in data.get("choices") or []):
            self.complete = True
        usage = (data.get("message") or {}).get("usage") if kind == "message_start" else data.get("usage")
        if not isinstance(usage, dict):
            return
        for name, source in (
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("cache_read_input_tokens", ""),
            ("cache_creation_input_tokens", ""),
        ):
            value = usage.get(source, usage.get(name))
            if type(value) is int and not (kind == "message_delta" and name == "input_tokens" and value == 0):
                self.tokens[name] = value


@dataclass
class Tool:
    id: str = field(default_factory=lambda: protocol_id("toolu"))
    name: str = ""
    pending: list[str] = field(default_factory=list)
    sent_args: bool = False


class ChatStream:
    """每个下游内容块只打开一次。并行工具的参数按上游 index 独立收集，依次输出。"""

    def __init__(self, model: str, usage: Usage):
        self.model = model
        self.usage = usage
        self.started = self.finished = False
        self.index = -1
        self.active = None
        self.tools: dict[int, Tool] = {}
        self.reason = None
        self.trailing_text: list[tuple[str, str]] = []

    def _start(self):
        if not self.started:
            self.started = True
            initial = {"input_tokens": self.usage.tokens["input_tokens"], "output_tokens": 0}
            yield frame("message_start", message=message(self.model, initial))

    def _close(self):
        if self.active is None:
            return
        if isinstance(self.active, Tool) and not self.active.sent_args:
            yield self._args("{}")
        yield frame("content_block_stop", index=self.index)
        self.active = None

    def _args(self, args: str):
        return frame(
            "content_block_delta", index=self.index, delta={"type": "input_json_delta", "partial_json": args}
        )

    def _tool(self, tool: Tool):
        if self.active is not tool:
            yield from self._close()
            self.active = tool
            self.index += 1
            yield frame(
                "content_block_start",
                index=self.index,
                content_block={
                    "type": "tool_use",
                    "id": tool.id,
                    "name": tool.name or "unknown_tool",
                    "input": {},
                },
            )
        for args in tool.pending:
            yield self._args(args)
            tool.sent_args = True
        tool.pending.clear()

    def _text(self, kind, text):
        if self.active != kind:
            yield from self._close()
            self.index += 1
            self.active = kind
            yield frame("content_block_start", index=self.index, content_block={"type": kind, kind: ""})
        yield frame("content_block_delta", index=self.index, delta={"type": kind + "_delta", kind: text})

    def push(self, data):
        if self.finished:
            return
        if data == "[DONE]":
            yield from self.finish()
            return
        if not data.get("choices"):
            return
        choice = data["choices"][0]
        delta = choice.get("delta") or {}
        yield from self._start()
        for kind, text in (
            ("thinking", delta.get("reasoning_content") or delta.get("reasoning")),
            ("text", delta.get("content")),
        ):
            if not isinstance(text, str) or not text:
                continue
            # 工具参数可能与文本交错，不能提前关闭工具块，否则后续 JSON 片段会丢失。
            if isinstance(self.active, Tool):
                self.trailing_text.append((kind, text))
            else:
                yield from self._text(kind, text)

        for call in delta.get("tool_calls") or []:
            idx = call.get("index", 0)
            if idx not in self.tools:
                self.tools[idx] = Tool()
            tool = self.tools[idx]
            fn = call.get("function") or {}
            tool.id = call.get("id") or tool.id
            tool.name = tool.name or fn.get("name") or ""
            if args := fn.get("arguments"):
                tool.pending.append(args)
            if tool.name and tool is next(iter(self.tools.values())):
                yield from self._tool(tool)
        # 等待可能晚于 finish_reason 的 usage 帧。
        self.reason = choice.get("finish_reason") or self.reason

    def finish(self):
        if self.finished:
            return
        self.finished = True
        yield from self._start()
        for tool in self.tools.values():
            if tool.name or tool.pending:
                yield from self._tool(tool)
        for kind, text in self.trailing_text:
            yield from self._text(kind, text)
        yield from self._close()
        yield frame(
            "message_delta",
            delta={"stop_reason": stop_reason(self.reason, bool(self.tools)), "stop_sequence": None},
            usage=self.usage.tokens,
        )
        yield frame("message_stop")
