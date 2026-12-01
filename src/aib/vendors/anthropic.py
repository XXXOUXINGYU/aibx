"""Anthropic Messages 原生协议 HTTP 适配器（兼容 Python 3.7+）。"""

import json
from typing import Any, Dict, Iterator, List, Optional, Union

from .base import VendorAdapter
from ..files import FileInput, PreparedFile
from ..models import Response, Usage


_ANTHROPIC_JSON_INSTRUCTION = (
    "You MUST respond with valid JSON only, without any markdown fences, explanations, or extra text."
)


class AnthropicAdapter(VendorAdapter):
    """Anthropic Claude Messages API (v1) 适配器。"""

    DEFAULT_BASE_URL = "https://api.anthropic.com"
    DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
    DEFAULT_MAX_TOKENS = 4096

    def _normalize_base_url(self, url: str) -> str:
        cleaned = (url or self.DEFAULT_BASE_URL).strip()
        if cleaned.endswith("#"):
            cleaned = cleaned[:-1].rstrip("/")
            if cleaned.endswith("/messages"):
                return cleaned[: -len("/messages")]
            return cleaned

        cleaned = cleaned.rstrip("/")
        if cleaned.endswith("/v1/messages"):
            return cleaned[: -len("/messages")]
        if cleaned.endswith("/v1"):
            return cleaned
        return "{0}/v1".format(cleaned)

    def _build_headers(self) -> Dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": self.options.get("anthropic_version", self.DEFAULT_ANTHROPIC_VERSION),
            "Content-Type": "application/json",
        }

    def _build_user_content(
        self,
        prompt: str,
        prepared_files: List[PreparedFile],
    ) -> Union[str, List[Dict[str, Any]]]:
        if not prepared_files:
            return prompt

        blocks: List[Dict[str, Any]] = []
        for pf in prepared_files:
            if pf.kind == "image":
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": pf.mime_type,
                            "data": pf.base64_data,
                        },
                    }
                )
            elif pf.kind == "image_url":
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "url",
                            "url": pf.url,
                        },
                    }
                )
            elif pf.kind == "pdf":
                blocks.append(
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pf.base64_data,
                        },
                    }
                )
            elif pf.kind == "audio":
                raise ValueError(
                    "Anthropic Messages API does not support direct audio file input: '{0}'".format(
                        pf.filename
                    )
                )
            else:
                blocks.append({"type": "text", "text": pf.to_tagged_text()})

        if prompt:
            blocks.append({"type": "text", "text": prompt})
        return blocks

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
        max_tokens = merged_params.pop("max_tokens", self.DEFAULT_MAX_TOKENS)
        eff_json_mode = bool(json_mode or merged_params.pop("json_mode", False))
        # 避免跨协议误传 OpenAI 的 response_format 导致 Anthropic 报 400
        merged_params.pop("response_format", None)

        prepared_files = self._prepare_files(
            files,
            pdf_mode=pdf_mode,
            max_file_size_mb=max_file_size_mb,
            max_table_rows=max_table_rows,
        )

        msg_list: List[Dict[str, Any]] = []
        inferred_system = system
        if messages:
            for msg in messages:
                if msg.get("role") == "system" and isinstance(msg.get("content"), str):
                    inferred_system = (
                        "{0}\n{1}".format(inferred_system, msg["content"])
                        if inferred_system
                        else msg["content"]
                    )
                else:
                    msg_list.append(msg)

        if eff_json_mode:
            inferred_system = (
                "{0}\n{1}".format(inferred_system, _ANTHROPIC_JSON_INSTRUCTION)
                if inferred_system
                else _ANTHROPIC_JSON_INSTRUCTION
            )

        if prompt or prepared_files or not msg_list:
            msg_list.append(
                {
                    "role": "user",
                    "content": self._build_user_content(prompt, prepared_files),
                }
            )

        payload: Dict[str, Any] = {
            "model": target_model,
            "max_tokens": max_tokens,
            "messages": msg_list,
        }
        if inferred_system:
            payload["system"] = inferred_system
        if stream:
            payload["stream"] = True
        payload.update(merged_params)

        url = "{0}/messages".format(self.base_url)

        if stream:
            event_iter = self._iter_sse_events(
                url=url,
                payload=payload,
                headers=custom_headers,
                timeout=timeout,
                max_retries=max_retries,
            )

            def _chunk_gen() -> Iterator[str]:
                for event_name, data_str in event_iter:
                    if not data_str or data_str.strip() == "[DONE]":
                        continue
                    try:
                        evt = json.loads(data_str)
                    except ValueError:
                        continue
                    if not isinstance(evt, dict):
                        continue
                    if event_name == "error" or evt.get("type") == "error":
                        self._raise_stream_error(evt.get("error") or evt, url)
                    if evt.get("type") == "content_block_delta":
                        delta = evt.get("delta") or {}
                        if isinstance(delta, dict) and delta.get("type") == "text_delta" and delta.get("text"):
                            yield delta["text"]

            return _chunk_gen()

        raw_json = self._request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=custom_headers,
            timeout=timeout,
            max_retries=max_retries,
        )
        if raw_json.get("type") == "error" or (raw_json.get("error") and not raw_json.get("content")):
            self._raise_stream_error(raw_json.get("error") or raw_json, url)

        texts: List[str] = []
        for block in raw_json.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                texts.append(block["text"])

        return Response(
            content="".join(texts),
            usage=Usage.from_anthropic(raw_json.get("usage")),
            raw=raw_json,
            model=raw_json.get("model", target_model),
        )

    def list_models(
        self,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> List[str]:
        """调用 GET {base_url}/models 拉取 Anthropic 可用模型列表。"""
        url = "{0}/models".format(self.base_url)
        raw_json = self._request_json(
            method="GET",
            url=url,
            timeout=timeout,
            max_retries=max_retries,
        )
        models: List[str] = []
        for item in raw_json.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
        return models
