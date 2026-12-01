"""AIBridge 统一门面入口、并发批量调用与动态模型发现（兼容 Python 3.7+）。"""

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, Optional, Union

from .files import DEFAULT_MAX_FILE_SIZE_MB, DEFAULT_MAX_TABLE_ROWS, FileInput
from .models import APIError, ProtocolType, Response
from .vendors import VendorAdapter, get_adapter, resolve_endpoint_config


class AIBridge:
    """
    纯净、透明的多供应商大模型桥接客户端。

    支持：
    - 内置供应商（openai / gemini / anthropic / kimi / qwen / deepseek）默认官方地址与自定义 base_url 覆盖
    - 任意第三方中转网关（不限制供应商名称，自动或显式匹配底层通信协议）
    - 主流本地文件、内存字节流与网络图片 URL 开箱兼容，带大文件体积与大表行数安全护栏
    - 瞬态网关错误自动退避重试、跨协议 JSON 模式、流式 SSE 与多线程并发批量处理
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        vendor: Optional[str] = None,
        base_url: Optional[str] = None,
        protocol: Optional[str] = None,
        timeout: Optional[float] = 60.0,
        headers: Optional[Dict[str, str]] = None,
        max_retries: int = 0,
        retry_backoff: float = 1.0,
        max_file_size_mb: Optional[float] = DEFAULT_MAX_FILE_SIZE_MB,
        max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
        no_proxy: bool = False,
        proxies: Optional[Dict[str, Optional[str]]] = None,
        **kwargs: Any
    ) -> None:
        if not api_key or not str(api_key).strip():
            raise ValueError("api_key is required and cannot be empty.")
        if not model or not str(model).strip():
            raise ValueError("model is required and cannot be empty.")

        if vendor is None and "provider" in kwargs:
            vendor = kwargs.pop("provider")

        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.headers = headers
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.max_file_size_mb = max_file_size_mb
        self.max_table_rows = max_table_rows
        self.no_proxy = bool(no_proxy)
        self.proxies = dict(proxies) if proxies else None

        self.vendor, self.protocol, resolved_url = resolve_endpoint_config(
            vendor=vendor,
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
        )

        self._adapter: VendorAdapter = get_adapter(
            api_key=self.api_key,
            vendor=self.vendor,
            protocol=self.protocol,
            model=self.model,
            base_url=resolved_url,
            timeout=self.timeout,
            headers=self.headers,
            max_retries=self.max_retries,
            retry_backoff=self.retry_backoff,
            max_file_size_mb=self.max_file_size_mb,
            max_table_rows=self.max_table_rows,
            no_proxy=self.no_proxy,
            proxies=self.proxies,
            **kwargs
        )
        self.base_url = self._adapter.base_url

    def close(self) -> None:
        """关闭底层 HTTP 连接池。"""
        self._adapter.close()

    def __enter__(self) -> "AIBridge":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def chat(
        self,
        prompt: str = "",
        files: Optional[List[FileInput]] = None,
        model: Optional[str] = None,
        system: Optional[str] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
        stream: bool = False,
        pdf_mode: str = "auto",
        json_mode: bool = False,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        max_file_size_mb: Optional[float] = None,
        max_table_rows: Optional[int] = None,
        **kwargs: Any
    ) -> Union[Response, Iterator[str]]:
        """发送对话请求（stream=False 返回 Response，stream=True 返回文本块迭代器）。"""
        return self._adapter.chat(
            prompt=prompt,
            files=files,
            model=model or self.model,
            system=system,
            messages=messages,
            stream=stream,
            pdf_mode=pdf_mode,
            json_mode=json_mode,
            timeout=timeout,
            max_retries=max_retries,
            max_file_size_mb=max_file_size_mb,
            max_table_rows=max_table_rows,
            **kwargs
        )

    def chat_many(
        self,
        items: List[Union[str, Dict[str, Any]]],
        max_workers: int = 5,
        return_exceptions: bool = False,
        **common_kwargs: Any
    ) -> List[Union[Response, Exception]]:
        """
        基于标准库线程池并发执行多条对话/文档分析任务，严格保持返回顺序与输入一致。

        Args:
            items: 任务列表，每项可为字符串 prompt，或字典参数包（如 {"prompt": "...", "files": [...]}）。
            max_workers: 最大并发线程数，默认 5。
            return_exceptions: 为 True 时捕获单项异常并原位返回 Exception 而不中断其余任务；
                               为 False（默认）时遇到异常立即抛出。
            **common_kwargs: 应用于全部任务的公共参数（如 system / temperature / json_mode / max_retries）。
        """
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1.")
        if common_kwargs.get("stream"):
            raise ValueError("chat_many() does not support stream=True.")
        if not items:
            return []

        def _run_one(item: Union[str, Dict[str, Any]]) -> Union[Response, Exception]:
            call_kwargs = dict(common_kwargs)
            if isinstance(item, str):
                call_kwargs["prompt"] = item
            elif isinstance(item, dict):
                if item.get("stream"):
                    raise ValueError("chat_many() does not support stream=True in item.")
                call_kwargs.update(item)
            else:
                raise ValueError("Each item in chat_many() must be str or dict.")
            call_kwargs["stream"] = False

            try:
                resp = self.chat(**call_kwargs)
                return resp  # type: ignore
            except Exception as exc:
                if return_exceptions:
                    return exc
                raise

        worker_count = min(max_workers, len(items))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(_run_one, item) for item in items]
            return [fut.result() for fut in futures]

    def list_models(
        self,
        keyword: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> List[str]:
        """查询当前客户端配置端点下的可用模型列表。"""
        models = self._adapter.list_models(timeout=timeout, max_retries=max_retries)
        if keyword:
            kw = keyword.lower()
            models = [m for m in models if kw in m.lower()]
        return models

    @property
    def adapter(self) -> VendorAdapter:
        """获取底层协议适配器实例。"""
        return self._adapter


def list_models(
    api_key: str,
    base_url: Optional[str] = None,
    vendor: Optional[str] = None,
    protocol: Optional[str] = None,
    keyword: Optional[str] = None,
    timeout: Optional[float] = 30.0,
    headers: Optional[Dict[str, str]] = None,
    max_retries: int = 0,
    no_proxy: bool = False,
    proxies: Optional[Dict[str, Optional[str]]] = None,
) -> List[str]:
    """
    根据 api_key 和可选 base_url 动态查询可用模型列表。

    当传入未知自定义 base_url 且未显式指定 vendor / protocol 时，
    会自动按 OpenAI -> Gemini -> Anthropic 顺序嗅探模型列表接口。
    """
    if not api_key or not str(api_key).strip():
        raise ValueError("api_key is required and cannot be empty.")

    if protocol or vendor:
        adapter = get_adapter(
            api_key=api_key,
            vendor=vendor,
            protocol=protocol,
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            max_retries=max_retries,
            no_proxy=no_proxy,
            proxies=proxies,
        )
        try:
            result = adapter.list_models(timeout=timeout, max_retries=max_retries)
        finally:
            adapter.close()
        if keyword:
            kw = keyword.lower()
            result = [m for m in result if kw in m.lower()]
        return result

    _, primary_proto, _ = resolve_endpoint_config(base_url=base_url, api_key=api_key)
    probe_order = [primary_proto]
    if base_url:
        for candidate in (
            ProtocolType.OPENAI.value,
            ProtocolType.GEMINI.value,
            ProtocolType.ANTHROPIC.value,
        ):
            if candidate not in probe_order:
                probe_order.append(candidate)

    first_error: Optional[Exception] = None
    for proto in probe_order:
        adapter = get_adapter(
            api_key=api_key,
            protocol=proto,
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            max_retries=max_retries,
            no_proxy=no_proxy,
            proxies=proxies,
        )
        try:
            models = adapter.list_models(timeout=timeout, max_retries=max_retries)
            if keyword:
                kw = keyword.lower()
                models = [m for m in models if kw in m.lower()]
            return models
        except APIError as exc:
            if first_error is None:
                first_error = exc
            if exc.status_code not in (400, 401, 403, 404, 405):
                raise
            continue
        finally:
            adapter.close()

    if first_error is not None:
        raise first_error
    return []
