"""供应商预设表、协议自动嗅探与适配器工厂（兼容 Python 3.7+）。"""

from typing import Any, Dict, Optional, Tuple

from .anthropic import AnthropicAdapter
from .base import VendorAdapter
from .gemini import GeminiAdapter
from .openai import OpenAIAdapter
from ..models import ProtocolType

__all__ = [
    "VendorAdapter",
    "OpenAIAdapter",
    "GeminiAdapter",
    "AnthropicAdapter",
    "VENDOR_PRESETS",
    "resolve_endpoint_config",
    "get_adapter",
]


# 内置主流供应商预设：(底层通信协议, 官方默认 base_url)
# 选择预设供应商但未传入 base_url 时自动采用官方地址；传入 base_url 时覆盖为自定义地址
VENDOR_PRESETS: Dict[str, Tuple[str, str]] = {
    "openai": (ProtocolType.OPENAI.value, "https://api.openai.com/v1"),
    "gemini": (ProtocolType.GEMINI.value, "https://generativelanguage.googleapis.com"),
    "google": (ProtocolType.GEMINI.value, "https://generativelanguage.googleapis.com"),
    "anthropic": (ProtocolType.ANTHROPIC.value, "https://api.anthropic.com"),
    "claude": (ProtocolType.ANTHROPIC.value, "https://api.anthropic.com"),
    "kimi": (ProtocolType.OPENAI.value, "https://api.moonshot.cn/v1"),
    "moonshot": (ProtocolType.OPENAI.value, "https://api.moonshot.cn/v1"),
    "qwen": (ProtocolType.OPENAI.value, "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "dashscope": (ProtocolType.OPENAI.value, "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "deepseek": (ProtocolType.OPENAI.value, "https://api.deepseek.com/v1"),
}

PROTOCOL_ADAPTERS = {
    ProtocolType.OPENAI.value: OpenAIAdapter,
    ProtocolType.GEMINI.value: GeminiAdapter,
    ProtocolType.ANTHROPIC.value: AnthropicAdapter,
}


def detect_protocol(
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> str:
    """
    当未显式指定 vendor 预设与 protocol 时，根据 base_url 或 api_key 静态推断通信协议。

    未知自定义中转站域名默认采用业界最通用的 'openai' 协议。
    """
    if base_url:
        lower_url = base_url.lower()
        if "generativelanguage.googleapis.com" in lower_url or "/v1beta" in lower_url:
            return ProtocolType.GEMINI.value
        if "api.anthropic.com" in lower_url:
            return ProtocolType.ANTHROPIC.value
        return ProtocolType.OPENAI.value

    if api_key:
        if api_key.startswith("AIza"):
            return ProtocolType.GEMINI.value
        if api_key.startswith("sk-ant-"):
            return ProtocolType.ANTHROPIC.value

    return ProtocolType.OPENAI.value


def resolve_endpoint_config(
    vendor: Optional[str] = None,
    protocol: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Tuple[str, str, str]:
    """
    综合解析 (vendor_label, protocol, effective_base_url)。

    规则：
    1. 若显式传入 protocol，验证后最高优先采用；
    2. 若 vendor 命中内置预设（如 'openai' / 'gemini' / 'kimi' / 'qwen'）：
       - 默认采用该预设对应的协议；
       - 未传 base_url 时自动回退至该预设的官方地址，传了则使用自定义 base_url；
    3. 若 vendor 未传或为任意自定义供应商名（如 'my_newapi'）：
       - 根据 base_url 或 api_key 自动推断协议（自定义网关默认走 'openai' 协议）；
       - 未传 base_url 时回退至推断协议的官方默认地址。
    """
    norm_vendor = vendor.strip().lower() if vendor else ""
    norm_protocol = protocol.strip().lower() if protocol else ""

    if norm_protocol and norm_protocol not in PROTOCOL_ADAPTERS:
        raise ValueError(
            "Unsupported protocol: '{0}'. Supported protocols: {1}".format(
                protocol, list(PROTOCOL_ADAPTERS.keys())
            )
        )

    if norm_vendor in VENDOR_PRESETS:
        preset_proto, preset_url = VENDOR_PRESETS[norm_vendor]
        final_proto = norm_protocol or preset_proto
        final_url = base_url or preset_url
        return norm_vendor, final_proto, final_url

    final_proto = norm_protocol or detect_protocol(base_url=base_url, api_key=api_key)
    default_url = PROTOCOL_ADAPTERS[final_proto].DEFAULT_BASE_URL
    final_url = base_url or default_url
    final_vendor = norm_vendor or final_proto
    return final_vendor, final_proto, final_url


def get_adapter(
    api_key: str,
    vendor: Optional[str] = None,
    protocol: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: Optional[float] = 60.0,
    headers: Optional[Dict[str, str]] = None,
    **kwargs: Any
) -> VendorAdapter:
    """根据供应商/协议配置创建对应的协议适配器实例。"""
    _, resolved_proto, resolved_url = resolve_endpoint_config(
        vendor=vendor,
        protocol=protocol,
        base_url=base_url,
        api_key=api_key,
    )
    adapter_cls = PROTOCOL_ADAPTERS[resolved_proto]
    return adapter_cls(
        api_key=api_key,
        model=model,
        base_url=resolved_url,
        timeout=timeout,
        headers=headers,
        **kwargs
    )
