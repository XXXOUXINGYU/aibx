"""Google Gemini 原生 REST API 适配器（兼容 Python 3.7+）。"""

import json
from typing import Any, Dict, Iterator, List, Optional, Union

from .base import VendorAdapter
from ..files import FileInput, PreparedFile
from ..models import Response, Usage


class GeminiAdapter(VendorAdapter):
    """Google Gemini REST API (v1beta) 适配器。"""

    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"

    def _normalize_base_url(self, url: str) -> str:
        cleaned = (url or self.DEFAULT_BASE_URL).strip()
        if cleaned.endswith("#"):
            return cleaned[:-1].rstrip("/")
        cleaned = cleaned.rstrip("/")
        if cleaned.endswith("/v1beta") or cleaned.endswith("/v1"):
            return cleaned
        return "{0}/v1beta".format(cleaned)

    def _build_headers(self) -> Dict[str, str]:
        return {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _clean_model_id(model: str) -> str:
        if model.startswith("models/"):
            return model[7:]
        return model

    @staticmethod
    def _convert_history_parts(msg_content: List[Any]) -> List[Dict[str, Any]]:
        """将 OpenAI 风格或原生 Gemini 风格的多模态历史块统一转换为合法的 Gemini parts。"""
        converted: List[Dict[str, Any]] = []
        for item in msg_content:
            if not isinstance(item, dict):
                continue
            part_type = item.get("type")
            if part_type == "text":
                converted.append({"text": item.get("text", "")})
            elif part_type == "image_url":
                img_url = (item.get("image_url") or {}).get("url", "")
                if img_url.startswith("data:") and ";base64," in img_url:
                    header, b64 = img_url.split(";base64,", 1)
                    mime = header[5:] or "image/png"
                    converted.append({"inlineData": {"mimeType": mime, "data": b64}})
            else:
                converted.append(item)
        return converted

    def _build_parts(
        self,
        prompt: str,
        prepared_files: List[PreparedFile],
        timeout: Optional[float] = None,
        max_file_size_mb: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        parts: List[Dict[str, Any]] = []
        for pf in prepared_files:
            if pf.kind in ("image", "pdf", "audio"):
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": pf.mime_type,
                            "data": pf.base64_data,
                        }
                    }
                )
            elif pf.kind == "image_url" and pf.url:
                mime, b64 = self._download_url_as_base64(
                    pf.url,
                    default_mime=pf.mime_type,
                    timeout=timeout,
                    max_file_size_mb=max_file_size_mb,
                )
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime,
                            "data": b64,
                        }
                    }
                )
            else:
                parts.append({"text": pf.to_tagged_text()})
        if prompt or not parts:
            parts.append({"text": prompt})
        return parts

    def _build_payload(
        self,
        prompt: str,
        prepared_files: List[PreparedFile],
        system: Optional[str],
        messages: Optional[List[Dict[str, Any]]],
        json_mode: bool,
        extra_kwargs: Dict[str, Any],
        timeout: Optional[float] = None,
        max_file_size_mb: Optional[float] = None,
    ) -> Dict[str, Any]:
        params = dict(extra_kwargs)
        contents: List[Dict[str, Any]] = []
        inferred_system = system

        if messages:
            for msg in messages:
                role = msg.get("role", "user")
                msg_content = msg.get("content", "")
                if role == "system":
                    if isinstance(msg_content, str):
                        inferred_system = (
                            "{0}\n{1}".format(inferred_system, msg_content)
                            if inferred_system
                            else msg_content
                        )
                    continue
                gemini_role = "model" if role in ("assistant", "model") else "user"
                if isinstance(msg_content, str):
                    contents.append({"role": gemini_role, "parts": [{"text": msg_content}]})
                elif isinstance(msg_content, list):
                    contents.append({"role": gemini_role, "parts": self._convert_history_parts(msg_content)})

        if prompt or prepared_files or not contents:
            contents.append(
                {
                    "role": "user",
                    "parts": self._build_parts(
                        prompt,
                        prepared_files,
                        timeout=timeout,
                        max_file_size_mb=max_file_size_mb,
                    ),
                }
            )

        payload: Dict[str, Any] = {"contents": contents}
        if inferred_system:
            payload["systemInstruction"] = {"parts": [{"text": inferred_system}]}

        gen_config: Dict[str, Any] = dict(params.pop("generationConfig", {}) or {})
        if "temperature" in params:
            gen_config["temperature"] = params.pop("temperature")
        if "max_tokens" in params:
            gen_config["maxOutputTokens"] = params.pop("max_tokens")
        if "top_p" in params:
            gen_config["topP"] = params.pop("top_p")
        if "top_k" in params:
            gen_config["topK"] = params.pop("top_k")
        if json_mode and "responseMimeType" not in gen_config:
            gen_config["responseMimeType"] = "application/json"
        if gen_config:
            payload["generationConfig"] = gen_config

        payload.update(params)
        return payload

    @staticmethod
    def _extract_candidate_text(raw_json: Dict[str, Any]) -> str:
        candidates = raw_json.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            return ""
        content_obj = candidates[0].get("content") or {}
        parts = content_obj.get("parts") or []
        texts: List[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                continue
            txt = part.get("text")
            if txt:
                texts.append(txt)
        return "".join(texts)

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

        clean_model = self._clean_model_id(target_model)
        merged_params = self._merge_request_params(kwargs)
        custom_headers = merged_params.pop("headers", None)
        eff_json_mode = bool(json_mode or merged_params.pop("json_mode", False))
        prepared_files = self._prepare_files(
            files,
            pdf_mode=pdf_mode,
            max_file_size_mb=max_file_size_mb,
            max_table_rows=max_table_rows,
        )

        payload = self._build_payload(
            prompt=prompt,
            prepared_files=prepared_files,
            system=system,
            messages=messages,
            json_mode=eff_json_mode,
            extra_kwargs=merged_params,
            timeout=timeout,
            max_file_size_mb=max_file_size_mb,
        )

        if stream:
            url = "{0}/models/{1}:streamGenerateContent".format(self.base_url, clean_model)
            event_iter = self._iter_sse_events(
                url=url,
                payload=payload,
                params={"alt": "sse"},
                headers=custom_headers,
                timeout=timeout,
                max_retries=max_retries,
            )

            def _chunk_gen() -> Iterator[str]:
                for _, data_str in event_iter:
                    if not data_str or data_str.strip() == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data_str)
                    except ValueError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if chunk.get("error"):
                        self._raise_stream_error(chunk["error"], url)
                    piece = self._extract_candidate_text(chunk)
                    if piece:
                        yield piece

            return _chunk_gen()

        url = "{0}/models/{1}:generateContent".format(self.base_url, clean_model)
        raw_json = self._request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=custom_headers,
            timeout=timeout,
            max_retries=max_retries,
        )
        if raw_json.get("error") and not raw_json.get("candidates"):
            self._raise_stream_error(raw_json["error"], url)

        content = self._extract_candidate_text(raw_json)
        return Response(
            content=content,
            usage=Usage.from_gemini(raw_json.get("usageMetadata")),
            raw=raw_json,
            model=raw_json.get("modelVersion", clean_model),
        )

    def list_models(
        self,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> List[str]:
        """调用 GET {base_url}/models 拉取 Gemini 可用模型列表。"""
        url = "{0}/models".format(self.base_url)
        models: List[str] = []
        page_token: Optional[str] = None

        while True:
            params: Dict[str, Any] = {"pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            raw_json = self._request_json(
                method="GET",
                url=url,
                params=params,
                timeout=timeout,
                max_retries=max_retries,
            )
            for item in raw_json.get("models") or []:
                if isinstance(item, dict) and item.get("name"):
                    models.append(self._clean_model_id(str(item["name"])))
            page_token = raw_json.get("nextPageToken")
            if not page_token:
                break

        return models
