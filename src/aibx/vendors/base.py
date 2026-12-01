"""协议适配器抽象基类与通用 HTTP / SSE / 退避重试通信工具（兼容 Python 3.7+）。"""

from abc import ABC, abstractmethod
import base64
import json
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

import requests
from requests.adapters import HTTPAdapter

from ..files import (
    DEFAULT_MAX_FILE_SIZE_MB,
    DEFAULT_MAX_TABLE_ROWS,
    FileInput,
    PreparedFile,
    prepare_file,
)
from ..models import APIError, Response


# 仅对上游瞬态限流与网关抖动状态码执行自动重试
RETRYABLE_STATUS_CODES = {429, 502, 503, 504}
RETRYABLE_REQUEST_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
)


class VendorAdapter(ABC):
    """
    AI 协议适配器抽象基类。

    负责与具体协议端点（OpenAI / Gemini / Anthropic）进行透明的 HTTP / SSE 通信，
    并提供连接池调优、可选瞬态退避重试以及统一的文件预处理支持。
    """

    DEFAULT_BASE_URL = ""
    ADAPTER_OPTION_KEYS = {"anthropic_version"}

    def __init__(
        self,
        api_key: str,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = 60.0,
        headers: Optional[Dict[str, str]] = None,
        session: Optional[requests.Session] = None,
        max_retries: int = 0,
        retry_backoff: float = 1.0,
        max_file_size_mb: Optional[float] = DEFAULT_MAX_FILE_SIZE_MB,
        max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
        pool_maxsize: int = 32,
        no_proxy: bool = False,
        proxies: Optional[Dict[str, Optional[str]]] = None,
        **kwargs: Any
    ) -> None:
        if not api_key:
            raise ValueError("api_key is required.")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0.")
        if retry_backoff < 0:
            raise ValueError("retry_backoff must be >= 0.")

        self.api_key = api_key
        self.model = model
        self.raw_base_url = base_url or self.DEFAULT_BASE_URL
        self.base_url = self._normalize_base_url(self.raw_base_url)
        self.timeout = timeout
        self.extra_headers = dict(headers) if headers else {}
        self.max_retries = int(max_retries)
        self.retry_backoff = float(retry_backoff)
        self.max_file_size_mb = max_file_size_mb
        self.max_table_rows = max_table_rows
        self.no_proxy = bool(no_proxy)
        self.proxies: Optional[Dict[str, Optional[str]]] = dict(proxies) if proxies else None

        self.options: Dict[str, Any] = {}
        self.default_params: Dict[str, Any] = {}
        for key, value in kwargs.items():
            if key in self.ADAPTER_OPTION_KEYS:
                self.options[key] = value
            else:
                self.default_params[key] = value

        self._owns_session = session is None
        if session is not None:
            self._session = session
        else:
            sess = requests.Session()
            if self.no_proxy:
                sess.trust_env = False
                sess.proxies = {"http": None, "https": None}
            elif self.proxies:
                sess.proxies.update(self.proxies)
            # 扩容默认连接池（默认仅 10），提升多线程并发调用吞吐并避免连接池满警告
            adapter = HTTPAdapter(pool_connections=max(16, pool_maxsize), pool_maxsize=pool_maxsize)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._session = sess

    def close(self) -> None:
        """关闭内部创建的 HTTP 连接池（外部传入的共享 Session 不会被关闭）。"""
        if self._owns_session and self._session is not None:
            self._session.close()

    def _merge_request_params(self, call_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """合并实例初始化级默认参数与单次 chat() 调用参数（单次调用优先，不修改原字典）。"""
        merged = dict(self.default_params)
        merged.update(call_kwargs)
        merged.pop("no_proxy", None)
        merged.pop("proxies", None)
        return merged

    def _transport_kwargs(self) -> Dict[str, Any]:
        """为外部传入的共享 Session 提供请求级代理覆盖参数（内部自建 Session 已在实例级配置）。"""
        if not self._owns_session:
            if self.no_proxy:
                return {"proxies": {"http": None, "https": None}}
            if self.proxies is not None:
                return {"proxies": self.proxies}
        return {}

    @abstractmethod
    def _normalize_base_url(self, url: str) -> str:
        """规范化当前协议的 base_url。"""
        ...

    @abstractmethod
    def _build_headers(self) -> Dict[str, str]:
        """构建当前协议所需的 HTTP 请求头。"""
        ...

    @abstractmethod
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
        """发送对话请求（支持同步返回 Response 或流式返回文本迭代器）。"""
        ...

    @abstractmethod
    def list_models(
        self,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> List[str]:
        """查询当前 base_url + api_key 下可用的模型 ID 列表。"""
        ...

    def _prepare_files(
        self,
        files: Optional[List[FileInput]],
        pdf_mode: str = "auto",
        max_file_size_mb: Optional[float] = None,
        max_table_rows: Optional[int] = None,
    ) -> List[PreparedFile]:
        """批量校验并预处理输入文件列表。"""
        if not files:
            return []
        eff_size = self.max_file_size_mb if max_file_size_mb is None else max_file_size_mb
        eff_rows = self.max_table_rows if max_table_rows is None else max_table_rows
        return [
            prepare_file(
                f,
                pdf_mode=pdf_mode,
                max_file_size_mb=eff_size,
                max_table_rows=eff_rows,
            )
            for f in files
        ]

    def _download_url_as_base64(
        self,
        url: str,
        default_mime: str = "image/jpeg",
        timeout: Optional[float] = None,
        max_file_size_mb: Optional[float] = None,
    ) -> Tuple[str, str]:
        """安全流式下载远程图片 URL 并转换为 (mime_type, base64_data)，带体积上限防护。"""
        eff_timeout = self.timeout if timeout is None else timeout
        eff_limit_mb = self.max_file_size_mb if max_file_size_mb is None else max_file_size_mb
        max_bytes = int(eff_limit_mb * 1024 * 1024) if (eff_limit_mb is not None and eff_limit_mb > 0) else None

        resp = self._session.request("GET", url, timeout=eff_timeout, stream=True, **self._transport_kwargs())
        try:
            self._raise_for_error(resp)
            content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            mime_type = content_type if content_type.startswith("image/") else default_mime

            chunks: List[bytes] = []
            total_size = 0
            if hasattr(resp, "iter_content"):
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total_size += len(chunk)
                    if max_bytes is not None and total_size > max_bytes:
                        raise ValueError(
                            "Remote file '{0}' exceeds max_file_size_mb limit ({1} MB).".format(
                                url, eff_limit_mb
                            )
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks)
            else:
                raw = resp.content
                if max_bytes is not None and len(raw) > max_bytes:
                    raise ValueError(
                        "Remote file '{0}' exceeds max_file_size_mb limit ({1} MB).".format(
                            url, eff_limit_mb
                        )
                    )
            return mime_type, base64.b64encode(raw).decode("ascii")
        finally:
            resp.close()

    def _merge_headers(self, custom_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """合并协议默认请求头、实例级 headers 与单次请求 headers。"""
        merged = self._build_headers()
        if self.extra_headers:
            merged.update(self.extra_headers)
        if custom_headers:
            merged.update(custom_headers)
        return merged

    def _raise_for_error(self, resp: requests.Response) -> None:
        """若 HTTP 状态码非 2xx，抛出保留完整原始响应信息的 APIError。"""
        if 200 <= resp.status_code < 300:
            return
        body: Any
        try:
            body = resp.json()
        except ValueError:
            body = resp.text

        detail = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        msg = "HTTP {0} error from {1}: {2}".format(resp.status_code, resp.url, detail)
        raise APIError(
            message=msg,
            status_code=resp.status_code,
            response_body=body,
            headers=dict(resp.headers),
        )

    @staticmethod
    def _raise_stream_error(error_obj: Any, url: str) -> None:
        """当网关在 HTTP 200 的 SSE 流中途返回 error 事件块时抛出透明 APIError。"""
        status_code = 500
        if isinstance(error_obj, dict):
            raw_code = error_obj.get("code") or error_obj.get("status")
            if isinstance(raw_code, int) and 400 <= raw_code < 600:
                status_code = raw_code
        detail = error_obj if isinstance(error_obj, str) else json.dumps(error_obj, ensure_ascii=False)
        raise APIError(
            message="Stream error from {0}: {1}".format(url, detail),
            status_code=status_code,
            response_body={"error": error_obj},
        )

    def _compute_retry_delay(self, attempt: int, headers: Optional[Dict[str, str]] = None) -> float:
        """计算退避等待秒数（优先尊重 Retry-After 响应头，单次封顶 60s）。"""
        if headers:
            for k, v in headers.items():
                if k.lower() == "retry-after":
                    try:
                        parsed = float(str(v).strip())
                        if parsed >= 0:
                            return min(parsed, 60.0)
                    except ValueError:
                        pass
                    break
        return min(self.retry_backoff * (2 ** attempt), 30.0)

    def _execute_http_with_retry(
        self,
        send_fn: Callable[[], requests.Response],
        max_retries: Optional[int] = None,
    ) -> requests.Response:
        """
        对瞬态网关错误（429/502/503/504）和网络超时/连接断开执行指数退避重试。
        """
        retries = self.max_retries if max_retries is None else int(max_retries)
        if retries < 0:
            retries = 0

        attempt = 0
        while True:
            try:
                resp = send_fn()
            except RETRYABLE_REQUEST_EXCEPTIONS:
                if attempt >= retries:
                    raise
                delay = self._compute_retry_delay(attempt)
                if delay > 0:
                    time.sleep(delay)
                attempt += 1
                continue

            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < retries:
                delay = self._compute_retry_delay(attempt, headers=dict(resp.headers))
                resp.close()
                if delay > 0:
                    time.sleep(delay)
                attempt += 1
                continue

            return resp

    def _request_json(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """发送标准 JSON HTTP 请求并解析返回字典（支持可选自动重试）。"""
        effective_timeout = self.timeout if timeout is None else timeout
        req_headers = self._merge_headers(headers)

        resp = self._execute_http_with_retry(
            lambda: self._session.request(
                method=method,
                url=url,
                json=payload,
                params=params,
                headers=req_headers,
                timeout=effective_timeout,
                **self._transport_kwargs()
            ),
            max_retries=max_retries,
        )
        self._raise_for_error(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise APIError(
                message="Invalid JSON response from {0}: {1}".format(resp.url, resp.text[:500]),
                status_code=resp.status_code,
                response_body=resp.text,
                headers=dict(resp.headers),
            ) from exc
        if isinstance(data, dict):
            return data
        return {"data": data}

    def _iter_sse_events(
        self,
        url: str,
        payload: Dict[str, Any],
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Iterator[Tuple[Optional[str], str]]:
        """
        发送流式 POST 请求并逐条解析 Server-Sent Events (SSE) 事件。

        建连阶段支持瞬态重试；强制按 UTF-8 解码字节行，避免中文乱码。
        """
        effective_timeout = self.timeout if timeout is None else timeout
        req_headers = self._merge_headers(headers)
        req_headers.setdefault("Accept", "text/event-stream")

        resp = self._execute_http_with_retry(
            lambda: self._session.post(
                url=url,
                json=payload,
                params=params,
                headers=req_headers,
                timeout=effective_timeout,
                stream=True,
                **self._transport_kwargs()
            ),
            max_retries=max_retries,
        )
        if not (200 <= resp.status_code < 300):
            try:
                _ = resp.content
                self._raise_for_error(resp)
            finally:
                resp.close()

        def _generator() -> Iterator[Tuple[Optional[str], str]]:
            try:
                current_event: Optional[str] = None
                data_lines: List[str] = []
                for raw_line in resp.iter_lines(decode_unicode=False):
                    if raw_line is None:
                        continue
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
                    if not line:
                        if data_lines:
                            yield current_event, "\n".join(data_lines)
                            data_lines = []
                        current_event = None
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        current_event = line[6:].strip()
                    elif line.startswith("data:"):
                        val = line[5:]
                        if val.startswith(" "):
                            val = val[1:]
                        data_lines.append(val)
                if data_lines:
                    yield current_event, "\n".join(data_lines)
            finally:
                resp.close()

        return _generator()
