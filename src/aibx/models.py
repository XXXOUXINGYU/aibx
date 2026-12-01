"""AI Bridge 核心数据模型与异常定义（兼容 Python 3.7+）。"""

from dataclasses import dataclass
from enum import Enum
import json
import re
from typing import Any, Dict, Optional


# 匹配模型输出的 Markdown JSON 代码块围栏（如 ```json ... ``` 或 ``` ... ```）
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


class ProtocolType(str, Enum):
    """底层 HTTP 通信协议类型枚举。"""

    OPENAI = "openai"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"


class VendorType(str, Enum):
    """内置预设供应商枚举（同时允许传入任意自定义供应商字符串）。"""

    OPENAI = "openai"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"
    CLAUDE = "claude"
    KIMI = "kimi"
    QWEN = "qwen"
    DEEPSEEK = "deepseek"


class AIBridgeError(Exception):
    """AI Bridge 基础异常类。"""


class APIError(AIBridgeError):
    """
    上游模型服务或中转网关返回的非 2xx HTTP 异常或 SSE 流内错误事件。

    遵循透明桥接原则，完整保留 HTTP 状态码、原始响应体与响应头。
    """

    def __init__(
        self,
        message: str,
        status_code: int,
        response_body: Any = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.headers = headers or {}


@dataclass
class Usage:
    """跨协议归一化的 Token 用量统计。"""

    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None

    @classmethod
    def from_openai(cls, usage: Optional[Dict[str, Any]]) -> "Usage":
        """从 OpenAI 兼容协议的 usage 字典构建。"""
        if not usage or not isinstance(usage, dict):
            return cls()
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        total = usage.get("total_tokens")
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
        )

    @classmethod
    def from_gemini(cls, metadata: Optional[Dict[str, Any]]) -> "Usage":
        """从 Gemini REST API 的 usageMetadata 字典构建。"""
        if not metadata or not isinstance(metadata, dict):
            return cls()
        prompt = metadata.get("promptTokenCount")
        completion = metadata.get("candidatesTokenCount")
        total = metadata.get("totalTokenCount")
        if completion is None and prompt is not None and total is not None:
            completion = max(0, total - prompt)
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
        )

    @classmethod
    def from_anthropic(cls, usage: Optional[Dict[str, Any]]) -> "Usage":
        """从 Anthropic Messages API 的 usage 字典构建（含 Prompt Caching 输入统计）。"""
        if not usage or not isinstance(usage, dict):
            return cls()
        base_input = usage.get("input_tokens")
        cache_create = usage.get("cache_creation_input_tokens") or 0
        cache_read = usage.get("cache_read_input_tokens") or 0

        prompt: Optional[int] = None
        if base_input is not None or cache_create or cache_read:
            prompt = int(base_input or 0) + int(cache_create) + int(cache_read)

        completion = usage.get("output_tokens")
        total = None
        if prompt is not None and completion is not None:
            total = prompt + completion
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
        )


@dataclass
class Response:
    """
    统一的模型调用响应对象。

    Attributes:
        content: 模型原始回复文本，不做任何主观裁剪或改写。
        usage: 归一化后的 Token 消耗统计。
        raw: 上游返回的原始 JSON 字典，便于调试与提取扩展字段。
        model: 实际响应的模型名称（若上游返回）。
    """

    content: str
    usage: Usage
    raw: Optional[Dict[str, Any]] = None
    model: Optional[str] = None

    def json(self) -> Any:
        """
        将回复正文解析为 Python JSON 对象（dict / list 等）。

        自动兼容并剥离模型常见的 Markdown 代码围栏（如 ```json ... ```），
        不会修改 self.content 的原始值。解析失败时抛出 ValueError。
        """
        text = (self.content or "").strip()
        if not text:
            raise ValueError("Cannot parse JSON from empty response content.")

        # 1. 直接解析原始文本
        try:
            return json.loads(text)
        except ValueError:
            pass

        # 2. 提取 Markdown 代码围栏内的 JSON 内容
        for match in _JSON_FENCE_RE.finditer(text):
            candidate = match.group(1).strip()
            if not candidate:
                continue
            try:
                return json.loads(candidate)
            except ValueError:
                continue

        # 3. 回退尝试定位最外层 JSON 对象 {...} 或数组 [...]
        for open_ch, close_ch in (("{", "}"), ("[", "]")):
            start = text.find(open_ch)
            end = text.rfind(close_ch)
            if start != -1 and end > start:
                try:
                    return json.loads(text[start : end + 1])
                except ValueError:
                    continue

        preview = text[:200] + ("..." if len(text) > 200 else "")
        raise ValueError("Failed to parse response content as JSON: {0}".format(preview))

    def __str__(self) -> str:
        return self.content
