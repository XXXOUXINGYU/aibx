"""Kimi (Moonshot) adapter using OpenAI SDK."""

import base64
import mimetypes
from pathlib import Path
from typing import List, Optional

from openai import OpenAI

from .base import VendorAdapter
from ..models import Response, Usage


class KimiAdapter(VendorAdapter):
    """
    Moonshot Kimi adapter using OpenAI SDK.
    
    Supports:
    - File content extraction via Files API (PDF, DOC, etc.)
    - Vision models with base64 image input
    - Custom base_url for proxies
    """
    
    # Default endpoint and model
    DEFAULT_BASE_URL = "https://api.moonshot.cn/v1"
    DEFAULT_MODEL = "moonshot-v1-auto"
    
    def __init__(
        self,
        api_key: str,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        **kwargs
    ):
        super().__init__(
            api_key=api_key,
            model=model or self.DEFAULT_MODEL,
            base_url=base_url or self.DEFAULT_BASE_URL,
            timeout=timeout,
            **kwargs
        )
        
        self.client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout
        )
    
    def upload_file(self, file_path: Path) -> str:
        """
        Upload file to Kimi Files API.
        
        Returns:
            File ID for use in content extraction.
        """
        path = self._validate_file(file_path)
        
        with open(path, "rb") as f:
            uploaded = self.client.files.create(file=f, purpose="file-extract")
        
        return uploaded.id
    
    def extract_file_content(self, file_id: str) -> str:
        """
        Extract text content from an uploaded file.
        
        Uses Kimi's files.content API to retrieve the extracted text,
        which can then be passed to the model as context.
        
        Args:
            file_id: File ID from upload_file().
        
        Returns:
            Extracted text content of the file.
        """
        content = self.client.files.content(file_id=file_id)
        return content.text
    
    def _is_vision_model(self) -> bool:
        """Check if current model is a vision model."""
        return "vision" in self.model.lower()
    
    def chat(
        self,
        prompt: str,
        files: Optional[List[Path]] = None,
        **kwargs
    ) -> Response:
        """
        Send chat request to Kimi.
        
        For vision models: sends images as base64 content (OpenAI vision format).
        For document files: uploads, extracts text content, passes as system context.
        """
        messages = []
        
        if files and self._is_vision_model():
            # Vision model: separate images from non-image files
            image_parts = []
            non_image_paths = []
            
            for file_path in files:
                path = self._validate_file(Path(file_path))
                mime_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                if mime_type.startswith("image/"):
                    with open(path, "rb") as f:
                        b64_data = base64.b64encode(f.read()).decode("utf-8")
                    image_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64_data}"}
                    })
                else:
                    non_image_paths.append(path)
            
            # Extract text from non-image files as context
            for path in non_image_paths:
                file_id = self.upload_file(path)
                file_text = self.extract_file_content(file_id)
                messages.append({
                    "role": "system",
                    "content": file_text
                })
            
            if image_parts:
                # Has images: use multimodal format
                image_parts.append({"type": "text", "text": prompt})
                messages.append({"role": "user", "content": image_parts})
            else:
                # No images: plain text prompt
                messages.append({"role": "user", "content": prompt})
        
        elif files:
            # Non-vision model: upload files, extract content, pass as system context
            for file_path in files:
                path = self._validate_file(Path(file_path))
                file_id = self.upload_file(path)
                file_text = self.extract_file_content(file_id)
                messages.append({
                    "role": "system",
                    "content": file_text
                })
            messages.append({"role": "user", "content": prompt})
        
        else:
            # Pure text
            messages.append({"role": "user", "content": prompt})
        
        # Build request params - let API use its own defaults
        request_kwargs = {
            "model": self.model,
            "messages": messages,
        }
        if "temperature" in kwargs:
            request_kwargs["temperature"] = kwargs.pop("temperature")
        if "max_tokens" in kwargs:
            request_kwargs["max_tokens"] = kwargs.pop("max_tokens")
        request_kwargs.update(kwargs)
        
        # Send request
        completion = self.client.chat.completions.create(**request_kwargs)
        
        # Validate response
        if not completion.choices:
            return Response(
                content="",
                usage=Usage.from_openai(completion.usage),
                raw=completion
            )
        
        # Handle None content (e.g., when using tool_calls)
        content = completion.choices[0].message.content or ""
        
        return Response(
            content=content,
            usage=Usage.from_openai(completion.usage),
            raw=completion
        )
