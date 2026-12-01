"""
OpenAI 兼容协议 HTTP 适配器（兼容 Python 3.7+）。

通吃官方 OpenAI、Kimi、Qwen（兼容模式）、DeepSeek 以及 New-API / One-API / OpenRouter / Ollama 等中转网关。
"""

import json
from typing import Any, Dict, Iterator, List, Optional, Union
from urllib.parse import urlsplit

from .base import VendorAdapter
from ..files import FileInput, PreparedFile, extract_pdf_text, extract_pdf_text_from_bytes
from ..models import APIError, Response, Usage


class OpenAIAdapter(VendorAdapter):
    """OpenAI Chat Completions 兼容协议适配器。"""

    DEFAULT_BASE_URL = "https://api.openai.com/v1"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._exact_chat_endpoint: Optional[str] = None
        super().__init__(*args, **kwargs)

    def _normalize_base_url(self, url: str) -> str:
        """
        智能规范化 OpenAI 兼容端点 URL：
        - 若以 '#' 结尾：保持原路径，不自动补 '/v1'（若直接以 '/chat/completions#' 结尾则锁定为精确对话地址）
        - 若误带 '/chat/completions' 后缀：自动剥离还原为基础路径
        - 若仅包含域名无路径（如 'https://my-relay.com'）：自动补全 '/v1'
        - 若已包含自定义版本路径（如 '/v1'、'/v4'、'/compatible-mode/v1'）：保留原路径
        """
        cleaned = (url or self.DEFAULT_BASE_URL).strip()
        force_raw = cleaned.endswith("#")
        if force_raw:
            cleaned = cleaned[:-1].rstrip("/")
            if cleaned.endswith("/chat/completions"):
                self._exact_chat_endpoint = cleaned
                return cleaned[: -len("/chat/completions")]
            return cleaned

        cleaned = cleaned.rstrip("/")
        if cleaned.endswith("/chat/completions"):
            cleaned = cleaned[: -len("/chat/completions")].rstrip("/")

        parsed = urlsplit(cleaned)
        if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
            return "{0}/v1".format(cleaned)
        return cleaned

    def _build_headers(self) -> Dict[str, str]:
        return {
            "Authorization": "Bearer {0}".format(self.api_key),
            "Content-Type": "application/json",
        }

    def _chat_url(self) -> str:
        if self._exact_chat_endpoint:
            return self._exact_chat_endpoint
        return "{0}/chat/completions".format(self.base_url)

    @staticmethod
    def _populate_fallback_pdf_texts(prepared_files: List[PreparedFile]) -> bool:
        """
        尝试为二进制 PDF 附件提取本地文本（支持内存字节流与本地磁盘文件）。

        Returns:
            若所有 PDF 均提取到非空文本则返回 True；若存在纯扫描件提取为空则返回 False（避免静默发送空标签）。
        """
        for pf in prepared_files:
            if pf.kind == "pdf":
                if pf.text_content is None:
                    if pf.raw_bytes is not None:
                        pf.text_content = extract_pdf_text_from_bytes(pf.raw_bytes)
                    elif pf.path is not None:
                        pf.text_content = extract_pdf_text(pf.path)
                    else:
                        return False
                if not pf.text_content.strip():
                    return False
        return True

    def _build_user_content(
        self,
        prompt: str,
        prepared_files: List[PreparedFile],
        force_pdf_as_text: bool = False,
    ) -> Union[str, List[Dict[str, Any]]]:
        """根据预处理文件构建 user 消息的 content 字段。"""
        if not prepared_files:
            return prompt

        has_multimodal = False
        for pf in prepared_files:
            if pf.kind in ("image", "image_url", "audio"):
                has_multimodal = True
                break
            if pf.kind == "pdf" and not force_pdf_as_text:
                has_multimodal = True
                break

        if not has_multimodal:
            segments: List[str] = []
            for pf in prepared_files:
                segments.append(pf.to_tagged_text())
            if prompt:
                segments.append(prompt)
            return "\n\n".join(segments)

        parts: List[Dict[str, Any]] = []
        for pf in prepared_files:
            if pf.kind == "image":
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:{0};base64,{1}".format(pf.mime_type, pf.base64_data)
                        },
                    }
                )
            elif pf.kind == "image_url":
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": pf.url},
                    }
                )
            elif pf.kind == "pdf":
                if force_pdf_as_text:
                    parts.append({"type": "text", "text": pf.to_tagged_text()})
                else:
                    parts.append(
                        {
                            "type": "file",
                            "file": {
                                "filename": pf.filename,
                                "file_data": "data:application/pdf;base64,{0}".format(pf.base64_data),
                            },
                        }
                    )
            elif pf.kind == "audio":
                audio_fmt = "wav" if "wav" in pf.mime_type else "mp3"
                parts.append(
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": pf.base64_data,
                            "format": audio_fmt,
                        },
                    }
                )
            else:
                parts.append({"type": "text", "text": pf.to_tagged_text()})

        if prompt:
            parts.append({"type": "text", "text": prompt})
        return parts

    def _build_payload(
        self,
        target_model: str,
        prompt: str,
        prepared_files: List[PreparedFile],
        system: Optional[str],
        messages: Optional[List[Dict[str, Any]]],
        stream: bool,
        json_mode: bool,
        extra_kwargs: Dict[str, Any],
        force_pdf_as_text: bool = False,
    ) -> Dict[str, Any]:
        msg_list: List[Dict[str, Any]] = []
        if system:
            msg_list.append({"role": "system", "content": system})

        has_non_system_history = False
        if messages:
            for m in messages:
                msg_list.append(m)
                if m.get("role") != "system":
                    has_non_system_history = True

        if prompt or prepared_files or not has_non_system_history:
            user_content = self._build_user_content(
                prompt=prompt,
                prepared_files=prepared_files,
                force_pdf_as_text=force_pdf_as_text,
            )
            msg_list.append({"role": "user", "content": user_content})

        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": msg_list,
        }
        if stream:
            payload["stream"] = True
        payload.update(extra_kwargs)
        if json_mode and "response_format" not in payload:
            payload["response_format"] = {"type": "json_object"}
        return payload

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
        target_model = model or self.model
        if not target_model:
            raise ValueError("model is required for chat().")

        merged_params = self._merge_request_params(kwargs)
        custom_headers = merged_params.pop("headers", None)
        eff_json_mode = bool(json_mode or merged_params.pop("json_mode", False))
        prepared_files = self._prepare_files(
            files,
            pdf_mode=pdf_mode,
            max_file_size_mb=max_file_size_mb,
            max_table_rows=max_table_rows,
        )
        has_binary_pdf = any(pf.kind == "pdf" for pf in prepared_files)

        payload = self._build_payload(
            target_model=target_model,
            prompt=prompt,
            prepared_files=prepared_files,
            system=system,
            messages=messages,
            stream=stream,
            json_mode=eff_json_mode,
            extra_kwargs=merged_params,
            force_pdf_as_text=False,
        )

        if stream:
            try:
                return self._stream_chat(
                    payload,
                    custom_headers=custom_headers,
                    timeout=timeout,
                    max_retries=max_retries,
                )
            except APIError as exc:
                if (
                    pdf_mode == "auto"
                    and has_binary_pdf
                    and exc.status_code in (400, 415, 422)
                    and self._populate_fallback_pdf_texts(prepared_files)
                ):
                    fallback_payload = self._build_payload(
                        target_model=target_model,
                        prompt=prompt,
                        prepared_files=prepared_files,
                        system=system,
                        messages=messages,
                        stream=True,
                        json_mode=eff_json_mode,
                        extra_kwargs=merged_params,
                        force_pdf_as_text=True,
                    )
                    return self._stream_chat(
                        fallback_payload,
                        custom_headers=custom_headers,
                        timeout=timeout,
                        max_retries=max_retries,
                    )
                raise

        try:
            raw_json = self._request_json(
                method="POST",
                url=self._chat_url(),
                payload=payload,
                headers=custom_headers,
                timeout=timeout,
                max_retries=max_retries,
            )
        except APIError as exc:
            if (
                pdf_mode == "auto"
                and has_binary_pdf
                and exc.status_code in (400, 415, 422)
                and self._populate_fallback_pdf_texts(prepared_files)
            ):
                fallback_payload = self._build_payload(
                    target_model=target_model,
                    prompt=prompt,
                    prepared_files=prepared_files,
                    system=system,
                    messages=messages,
                    stream=False,
                    json_mode=eff_json_mode,
                    extra_kwargs=merged_params,
                    force_pdf_as_text=True,
                )
                raw_json = self._request_json(
                    method="POST",
                    url=self._chat_url(),
                    payload=fallback_payload,
                    headers=custom_headers,
                    timeout=timeout,
                    max_retries=max_retries,
                )
            else:
                raise

        if "error" in raw_json and raw_json["error"] and not raw_json.get("choices"):
            self._raise_stream_error(raw_json["error"], self._chat_url())

        choices = raw_json.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            message_obj = choices[0].get("message") or {}
            msg_content = message_obj.get("content")
            if isinstance(msg_content, str):
                content = msg_content
            elif isinstance(msg_content, list):
                content = "".join(
                    part.get("text", "")
                    for part in msg_content
                    if isinstance(part, dict) and part.get("type") == "text"
                )

        return Response(
            content=content,
            usage=Usage.from_openai(raw_json.get("usage")),
            raw=raw_json,
            model=raw_json.get("model", target_model),
        )

    def _stream_chat(
        self,
        payload: Dict[str, Any],
        custom_headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Iterator[str]:
        chat_url = self._chat_url()
        event_iter = self._iter_sse_events(
            url=chat_url,
            payload=payload,
            headers=custom_headers,
            timeout=timeout,
            max_retries=max_retries,
        )

        def _chunk_gen() -> Iterator[str]:
            for _, data_str in event_iter:
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    self._raise_stream_error(chunk["error"], chat_url)
                choices = chunk.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get("delta") or {}
                if isinstance(delta, dict):
                    text = delta.get("content")
                    if text:
                        yield text

        return _chunk_gen()

    def list_models(
        self,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> List[str]:
        """调用 GET {base_url}/models 获取可用模型 ID 列表。"""
        url = "{0}/models".format(self.base_url)
        raw_json = self._request_json(
            method="GET",
            url=url,
            timeout=timeout,
            max_retries=max_retries,
        )
        items = raw_json.get("data")
        if items is None and isinstance(raw_json.get("models"), list):
            items = raw_json.get("models")

        models: List[str] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    models.append(item)
                elif isinstance(item, dict):
                    mid = item.get("id") or item.get("name")
                    if mid:
                        models.append(str(mid))
        return models
