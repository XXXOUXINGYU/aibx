"""AI Bridge v2 核心功能、边缘缺陷回归、生产级增强与 Python 3.7 兼容性完整测试套件。"""

import ast
import io
import json
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional
import zipfile

import pytest
import requests

from aibx import AIBridge, APIError, ProtocolType, Response, Usage, __version__, list_models
from aibx.files import prepare_file


# ============================================================
# 辅助构造函数：生成真实的 docx / xlsx / pptx / pdf 测试文件与 Mock Session
# ============================================================


def _build_sample_docx_bytes() -> bytes:
    """构造包含现代 SDT 内容控件、删除修订 (<w:del>)、Fallback 副本与 2x2 表格的真实 .docx 字节流。"""
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">
      <w:body>
        <w:sdt>
          <w:sdtContent>
            <w:p>
              <w:r><w:t>项目周报总结</w:t></w:r>
              <w:del><w:r><w:delText>已删除的草稿文字</w:delText></w:r></w:del>
              <mc:AlternateContent>
                <mc:Choice><w:r><w:t>（定稿）</w:t></w:r></mc:Choice>
                <mc:Fallback><w:r><w:t>（定稿）</w:t></w:r></mc:Fallback>
              </mc:AlternateContent>
            </w:p>
          </w:sdtContent>
        </w:sdt>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>模块</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>进度</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>支付网关</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>100%</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _build_sample_xlsx_bytes() -> bytes:
    """构造含前导 '/' OPC 路径、带空白缩进 <v> 共享字符串与稀疏列的真实 .xlsx 字节流。"""
    workbook_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
              xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
      <sheets>
        <sheet name="营收数据" sheetId="1" r:id="rId1"/>
      </sheets>
    </workbook>"""
    rels_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Target="/xl/worksheets/sheet1.xml"/>
    </Relationships>"""
    shared_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <si><t>季度</t></si>
      <si><t>利润</t></si>
      <si><t>Q1</t></si>
    </sst>"""
    sheet1_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData>
        <row r="1">
          <c r="A1" t="s"><v> 0 </v></c>
          <c r="C1" t="s"><v> 1 </v></c>
        </row>
        <row r="2">
          <c r="A2" t="s"><v>2</v></c>
          <c r="C2"><v>1280.5</v></c>
        </row>
      </sheetData>
    </worksheet>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
    return buf.getvalue()


def _create_sample_pptx(path: Path) -> None:
    """构造单页真实 .pptx 幻灯片文件。"""
    slide_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
           xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
      <p:cSld><p:spTree><p:sp><p:txBody>
        <a:p><a:r><a:t>年度战略规划</a:t></a:r></a:p>
      </p:txBody></p:sp></p:spTree></p:cSld>
    </p:sld>"""
    with zipfile.ZipFile(str(path), "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml.encode("utf-8"))


def _build_minimal_pdf_bytes(text: Optional[str] = "Hello AIB PDF") -> bytes:
    """生成带文本流或无文本流（模拟纯图片扫描件）的合法单页 PDF 字节流。"""
    stream_data = ("BT /F1 18 Tf 50 700 Td ({0}) Tj ET".format(text) if text else "").encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Length " + str(len(stream_data)).encode("ascii") + b" >>\nstream\n" + stream_data + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: List[int] = []
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)

    xref_pos = buf.tell()
    buf.write("xref\n0 {0}\n".format(len(objects) + 1).encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets:
        buf.write("{0:010d} 00000 n \n".format(off).encode("ascii"))
    buf.write(
        "trailer\n<< /Size {0} /Root 1 0 R >>\nstartxref\n{1}\n%%EOF\n".format(
            len(objects) + 1, xref_pos
        ).encode("ascii")
    )
    return buf.getvalue()


class MockHTTPResponse:
    """模拟 requests.Response 对象（支持 JSON、流式 SSE 与二进制内容）。"""

    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        sse_lines: Optional[List[str]] = None,
        raw_bytes: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        url: str = "https://mock.api/v1/chat/completions",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._sse_lines = sse_lines or []
        self.url = url
        self.headers = dict(headers) if headers else {"Content-Type": "application/json"}
        if raw_bytes is not None:
            self.content = raw_bytes
            self.text = ""
        elif json_data is not None:
            self.text = json.dumps(json_data, ensure_ascii=False)
            self.content = self.text.encode("utf-8")
        else:
            self.text = "\n".join(self._sse_lines)
            self.content = self.text.encode("utf-8")
        self.closed = False

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON body")
        return self._json_data

    def iter_lines(self, decode_unicode: bool = False):
        for line in self._sse_lines:
            yield line if decode_unicode else line.encode("utf-8")

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


class MockSession:
    """记录请求并按队列返回预设响应（或抛出异常）的会话桩。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []
        self.closed = False
        self._lock = threading.Lock()

    def request(self, method: str, url: str, **kwargs: Any) -> MockHTTPResponse:
        with self._lock:
            self.calls.append({"method": method, "url": url, **kwargs})
            item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        item.url = url
        return item

    def post(self, url: str, **kwargs: Any) -> MockHTTPResponse:
        return self.request("POST", url, **kwargs)

    def close(self) -> None:
        self.closed = True


# ============================================================
# 1. Python 3.7 严格语法与 AST 兼容性 + py.typed 标记守护测试
# ============================================================


def test_python37_syntax_and_py_typed_marker() -> None:
    """使用 feature_version=(3, 7) 编译 AST，确保未混入 Python 3.8+ 专属语法且包含 py.typed。"""
    root_dir = Path(__file__).resolve().parent.parent
    assert (root_dir / "src" / "aibx" / "py.typed").is_file()

    py_files = list((root_dir / "src" / "aibx").rglob("*.py")) + [root_dir / "test_sdk.py"]
    assert len(py_files) >= 8

    forbidden_methods = {"removeprefix", "removesuffix"}
    forbidden_typing_imports = {"Literal", "TypedDict", "Protocol", "Final", "Self", "TypeAlias"}

    for py_path in py_files:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path), feature_version=(3, 7))

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_methods:
                pytest.fail("{0} 使用了 Python 3.9+ 方法: .{1}()".format(py_path.name, node.attr))
            if isinstance(node, ast.ImportFrom) and node.module == "typing":
                for alias in node.names:
                    if alias.name in forbidden_typing_imports:
                        pytest.fail("{0} 从 typing 导入了 Python 3.8+ 符号: {1}".format(py_path.name, alias.name))


# ============================================================
# 2. 供应商路由、连接池调优、初始化默认参数透传与上下文管理器测试
# ============================================================


def test_vendor_defaults_url_normalization_and_pool_tuning() -> None:
    """验证官方默认地址、自定义 base_url、连接池扩容及上下文管理器安全关闭。"""
    with AIBridge(vendor="openai", api_key="sk-test", model="gpt-4o") as b_openai:
        assert b_openai.protocol == ProtocolType.OPENAI.value
        assert b_openai.base_url == "https://api.openai.com/v1"
        https_adapter = b_openai.adapter._session.get_adapter("https://")
        assert https_adapter._pool_maxsize >= 32

    b_raw_url = AIBridge(
        api_key="sk-corp",
        model="qwen-max",
        base_url="https://gw.corp.internal/llm#",
    )
    assert b_raw_url.base_url == "https://gw.corp.internal/llm"
    b_raw_url.close()

    ext_session = MockSession(
        [
            MockHTTPResponse(
                status_code=200,
                json_data={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )
        ]
    )
    with AIBridge(
        vendor="openai",
        api_key="sk-relay",
        model="gpt-4o",
        base_url="https://my-relay.example.com",
        temperature=0.15,
        session=ext_session,
    ) as bot:
        bot.chat(system="仅传 system 测试")
        sent_json = ext_session.calls[0]["json"]
        assert sent_json["temperature"] == 0.15
        assert len(sent_json["messages"]) == 2
        assert sent_json["messages"][1]["role"] == "user"
    assert not ext_session.closed


def test_required_api_key_and_model_validation() -> None:
    """验证 api_key 和 model 为必填项。"""
    with pytest.raises(ValueError, match="api_key"):
        AIBridge(api_key="", model="gpt-4o")
    with pytest.raises(ValueError, match="model"):
        AIBridge(api_key="sk-xxx", model="   ")


# ============================================================
# 3. 多格式文件解析、内存字节流、URL 及大文件/大表安全护栏测试
# ============================================================


def test_all_mainstream_file_formats_memory_streams_and_guardrails(tmp_path: Path) -> None:
    """验证磁盘/内存文件解析、大文件拦截、大表格行数截断与二进制防误判。"""
    # 1. PNG 图片（本地）
    png_file = tmp_path / "chart.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    pf_png = prepare_file(png_file)
    assert pf_png.kind == "image" and pf_png.mime_type == "image/png"

    # 2. Word (.docx) 内存字节流：验证 SDT 读取、删除修订过滤且 Fallback 不重复
    pf_docx = prepare_file(("spec.docx", _build_sample_docx_bytes()))
    assert "项目周报总结（定稿）" in (pf_docx.text_content or "")
    assert (pf_docx.text_content or "").count("（定稿）") == 1
    assert "已删除的草稿文字" not in (pf_docx.text_content or "")
    assert "| 支付网关 | 100% |" in (pf_docx.text_content or "")

    # 3. Excel (.xlsx) BytesIO 流：验证空白缩进共享字符串与稀疏列对齐
    pf_xlsx = prepare_file(("finance.xlsx", io.BytesIO(_build_sample_xlsx_bytes())))
    assert "| 季度 |  | 利润 |" in (pf_xlsx.text_content or "")
    assert "| Q1 |  | 1280.5 |" in (pf_xlsx.text_content or "")

    # 4. PPT (.pptx)
    pptx_file = tmp_path / "deck.pptx"
    _create_sample_pptx(pptx_file)
    assert "年度战略规划" in (prepare_file(pptx_file).text_content or "")

    # 5. 超大表格行数截断保护（8 行 CSV 设上限 3 行）
    csv_lines = ["colA,colB"] + ["row{0},{1}".format(i, i * 10) for i in range(1, 8)]
    pf_csv = prepare_file(("big.csv", "\n".join(csv_lines).encode("utf-8")), max_table_rows=3)
    assert "row2" in (pf_csv.text_content or "")
    assert "row3" not in (pf_csv.text_content or "")
    assert "剩余 5 行已省略" in (pf_csv.text_content or "")

    # 6. 大文件体积护栏拦截（本地磁盘文件与内存流均生效）
    big_file = tmp_path / "huge.txt"
    big_file.write_bytes(b"a" * 2048)
    with pytest.raises(ValueError, match="max_file_size_mb"):
        prepare_file(big_file, max_file_size_mb=0.001)
    with pytest.raises(ValueError, match="max_file_size_mb"):
        prepare_file(("huge_mem.txt", b"a" * 2048), max_file_size_mb=0.001)

    # 7. 网络图片 URL 识别
    pf_url = prepare_file("https://cdn.example.com/assets/banner.png?v=1")
    assert pf_url.kind == "image_url"
    assert pf_url.mime_type == "image/png"
    assert pf_url.url == "https://cdn.example.com/assets/banner.png?v=1"

    # 8. 二进制防误判拦截
    unknown_bin = tmp_path / "payload.dat"
    unknown_bin.write_bytes(bytes([1, 2, 3, 4, 5, 6, 7, 11, 14, 15] * 20))
    with pytest.raises(ValueError, match="Unsupported binary file format"):
        prepare_file(unknown_bin)


# ============================================================
# 4. Response.json() 与跨协议 json_mode 测试
# ============================================================


def test_response_json_parsing_and_cross_protocol_json_mode() -> None:
    """验证 Response.json() 自动剥离代码块围栏，以及三大协议 json_mode=True 正确映射。"""
    r_fenced = Response(
        content='好的，解析结果如下：\n```json\n{"amount": 99.5, "currency": "CNY"}\n```',
        usage=Usage(),
    )
    assert r_fenced.json() == {"amount": 99.5, "currency": "CNY"}
    # 确认原始 content 未被修改
    assert "```json" in r_fenced.content

    r_array = Response(content='结果：[1, 2, 3]', usage=Usage())
    assert r_array.json() == [1, 2, 3]

    with pytest.raises(ValueError, match="Failed to parse"):
        Response(content="这不是 JSON 文本", usage=Usage()).json()

    # OpenAI json_mode -> response_format
    oai_sess = MockSession(
        [MockHTTPResponse(status_code=200, json_data={"choices": [{"message": {"content": '{"ok": true}'}}]})]
    )
    oai_bot = AIBridge(vendor="openai", api_key="sk-1", model="gpt-4o", session=oai_sess)
    assert oai_bot.chat("返回json", json_mode=True).json() == {"ok": True}
    assert oai_sess.calls[0]["json"]["response_format"] == {"type": "json_object"}

    # Gemini json_mode -> generationConfig.responseMimeType
    gem_sess = MockSession(
        [MockHTTPResponse(status_code=200, json_data={"candidates": [{"content": {"parts": [{"text": '{"g": 1}'}]}}]})]
    )
    gem_bot = AIBridge(vendor="gemini", api_key="AIza1", model="gemini-2.0-flash", session=gem_sess)
    assert gem_bot.chat("返回json", json_mode=True).json() == {"g": 1}
    assert gem_sess.calls[0]["json"]["generationConfig"]["responseMimeType"] == "application/json"

    # Anthropic json_mode -> system 约束且不传非法 response_format
    ant_sess = MockSession(
        [MockHTTPResponse(status_code=200, json_data={"content": [{"type": "text", "text": '{"a": 2}'}]})]
    )
    ant_bot = AIBridge(vendor="anthropic", api_key="sk-ant-1", model="claude-3-7-sonnet", session=ant_sess)
    assert ant_bot.chat("返回json", json_mode=True, response_format={"type": "json_object"}).json() == {"a": 2}
    assert "response_format" not in ant_sess.calls[0]["json"]
    assert "valid JSON" in ant_sess.calls[0]["json"]["system"]


# ============================================================
# 5. 瞬态错误自动退避重试测试
# ============================================================


def test_transient_retry_with_retry_after_and_non_retryable_fail_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 429 / Timeout 自动重试成功且尊重 Retry-After；401 密钥错误绝不重试。"""
    slept: List[float] = []
    monkeypatch.setattr(time, "sleep", lambda sec: slept.append(sec))

    resp_429 = MockHTTPResponse(
        status_code=429,
        json_data={"error": "rate_limit"},
        headers={"Retry-After": "0.5"},
    )
    sess = MockSession(
        [
            resp_429,
            requests.exceptions.ReadTimeout("gateway timeout"),
            MockHTTPResponse(
                status_code=200,
                json_data={"choices": [{"message": {"content": "重试后成功"}}]},
            ),
        ]
    )
    bot = AIBridge(
        api_key="sk-relay",
        model="gpt-4o",
        base_url="https://relay.example.com/v1",
        max_retries=2,
        retry_backoff=0.2,
        session=sess,
    )
    resp = bot.chat("测试重试")
    assert resp.content == "重试后成功"
    assert len(sess.calls) == 3
    assert resp_429.closed
    assert slept == [0.5, 0.4]

    # 401 认证失败不应重试
    slept.clear()
    sess_401 = MockSession([MockHTTPResponse(status_code=401, json_data={"error": "bad key"})])
    bot_401 = AIBridge(api_key="sk-bad", model="gpt-4o", max_retries=3, session=sess_401)
    with pytest.raises(APIError) as exc_info:
        bot_401.chat("失败")
    assert exc_info.value.status_code == 401
    assert len(sess_401.calls) == 1
    assert slept == []


# ============================================================
# 6. 内存 PDF 自动降级、远程图片 URL 三协议适配与流中途报错测试
# ============================================================


def test_memory_pdf_fallback_remote_image_url_and_stream_error(tmp_path: Path) -> None:
    """验证内存 PDF 遇 400 自动降级提取文本、三协议网络图片 URL 适配及流中途报错拦截。"""
    # 内存流 PDF 遇 400 自动用 raw_bytes 降级成功
    pdf_bytes = _build_minimal_pdf_bytes("Memory PDF Fallback OK")
    sess_mem = MockSession(
        [
            MockHTTPResponse(status_code=400, json_data={"error": {"message": "Invalid type file"}}),
            MockHTTPResponse(status_code=200, json_data={"choices": [{"message": {"content": "ok"}}]}),
        ]
    )
    bot_mem = AIBridge(api_key="sk-1", model="deepseek-chat", base_url="https://relay.example.com/v1", session=sess_mem)
    assert bot_mem.chat("解析", files=[("mem.pdf", pdf_bytes)]).content == "ok"
    assert "Memory PDF Fallback OK" in sess_mem.calls[1]["json"]["messages"][0]["content"]

    # 纯扫描件空文本 PDF 不静默降级
    scanned_bytes = _build_minimal_pdf_bytes(None)
    sess_scan = MockSession([MockHTTPResponse(status_code=400, json_data={"error": "unsupported"})])
    bot_scan = AIBridge(api_key="sk-1", model="deepseek-chat", session=sess_scan)
    with pytest.raises(APIError):
        bot_scan.chat("扫描件", files=[("scan.pdf", scanned_bytes)])
    assert len(sess_scan.calls) == 1

    # OpenAI / Anthropic 直传远程图片 URL，Gemini 自动流式拉取转 inlineData
    img_url = "https://cdn.example.com/pic.png"
    oai_url_sess = MockSession([MockHTTPResponse(status_code=200, json_data={"choices": [{"message": {"content": "red"}}]})])
    AIBridge(vendor="openai", api_key="sk-1", model="gpt-4o", session=oai_url_sess).chat("看图", files=[img_url])
    assert oai_url_sess.calls[0]["json"]["messages"][0]["content"][0]["image_url"]["url"] == img_url

    ant_url_sess = MockSession([MockHTTPResponse(status_code=200, json_data={"content": [{"type": "text", "text": "red"}]})])
    AIBridge(vendor="anthropic", api_key="sk-ant-1", model="claude-3-7-sonnet", session=ant_url_sess).chat("看图", files=[img_url])
    assert ant_url_sess.calls[0]["json"]["messages"][0]["content"][0]["source"] == {"type": "url", "url": img_url}

    gem_url_sess = MockSession(
        [
            MockHTTPResponse(status_code=200, raw_bytes=b"\x89PNGfake", headers={"Content-Type": "image/png"}),
            MockHTTPResponse(status_code=200, json_data={"candidates": [{"content": {"parts": [{"text": "red"}]}}]}),
        ]
    )
    AIBridge(vendor="gemini", api_key="AIza1", model="gemini-2.0-flash", session=gem_url_sess).chat("看图", files=[img_url])
    assert gem_url_sess.calls[0]["method"] == "GET" and gem_url_sess.calls[0]["url"] == img_url
    assert gem_url_sess.calls[1]["json"]["contents"][0]["parts"][0]["inlineData"]["mimeType"] == "image/png"

    # SSE 流中途报错抛出 APIError
    sse_err_session = MockSession(
        [
            MockHTTPResponse(
                status_code=200,
                sse_lines=[
                    'data: {"choices": [{"delta": {"content": "前半句"}}]}',
                    "",
                    'data: {"error": {"code": 429, "message": "Rate limit reached mid-stream"}}',
                    "",
                ],
            )
        ]
    )
    stream_bot = AIBridge(api_key="sk-1", model="gpt-4o", session=sse_err_session)
    it = stream_bot.chat("流测试", stream=True)
    assert next(it) == "前半句"
    with pytest.raises(APIError) as err:
        list(it)
    assert err.value.status_code == 429

    # Anthropic 音频拦截与缓存 Token 统计
    mp3_file = tmp_path / "voice.mp3"
    mp3_file.write_bytes(b"ID3fakemp3")
    with pytest.raises(ValueError, match="audio"):
        AIBridge(vendor="anthropic", api_key="sk-ant-1", model="claude-3-7-sonnet").chat("听", files=[mp3_file])
    u = Usage.from_anthropic(
        {"input_tokens": 20, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 300, "output_tokens": 50}
    )
    assert u.prompt_tokens == 420 and u.total_tokens == 470


# ============================================================
# 7. chat_many() 并发保序批量调用与 list_models() 协议嗅探测试
# ============================================================


def test_chat_many_concurrency_ordering_and_error_isolation() -> None:
    """验证 chat_many 多线程下严格保持返回顺序，并支持 return_exceptions=True 隔离单条异常。"""

    class ConcurrentMockSession:
        def request(self, method: str, url: str, **kwargs: Any) -> MockHTTPResponse:
            prompt = kwargs["json"]["messages"][-1]["content"]
            if prompt == "task-0":
                time.sleep(0.05)  # 故意让第一个任务最慢完成，验证结果仍排在索引 0
            if prompt == "task-bad":
                return MockHTTPResponse(status_code=400, json_data={"error": "bad task"}, url=url)
            return MockHTTPResponse(
                status_code=200,
                json_data={"choices": [{"message": {"content": "done:" + prompt}}]},
                url=url,
            )

        def close(self) -> None:
            pass

    bot = AIBridge(api_key="sk-1", model="gpt-4o", session=ConcurrentMockSession())
    results = bot.chat_many(
        ["task-0", {"prompt": "task-bad"}, "task-2"],
        max_workers=3,
        return_exceptions=True,
        temperature=0.1,
    )
    assert isinstance(results[0], Response) and results[0].content == "done:task-0"
    assert isinstance(results[1], APIError) and results[1].status_code == 400
    assert isinstance(results[2], Response) and results[2].content == "done:task-2"

    with pytest.raises(ValueError, match="stream=True"):
        bot.chat_many(["a"], stream=True)


def test_gemini_history_conversion_and_model_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 Gemini 兼容 OpenAI 风格多轮 messages 以及未知网关自动模型嗅探。"""
    gemini_session = MockSession(
        [
            MockHTTPResponse(
                status_code=200,
                json_data={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "内部思考..."},
                                    {"text": "最终回答"},
                                ]
                            }
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 12, "totalTokenCount": 12},
                },
            )
        ]
    )
    g_bot = AIBridge(vendor="gemini", api_key="AIzaKey", model="models/gemini-2.5-flash", session=gemini_session)
    g_resp = g_bot.chat(
        prompt="继续",
        messages=[{"role": "user", "content": [{"type": "text", "text": "上一轮问题"}]}],
    )
    assert g_resp.content == "最终回答"
    assert g_resp.usage.completion_tokens == 0
    assert gemini_session.calls[0]["json"]["contents"][0]["parts"][0] == {"text": "上一轮问题"}

    def fake_request(self, method: str, url: str, **kwargs: Any) -> MockHTTPResponse:
        if url.endswith("/v1/models"):
            return MockHTTPResponse(status_code=404, json_data={"error": "not found"}, url=url)
        if url.endswith("/v1beta/models"):
            return MockHTTPResponse(
                status_code=200,
                json_data={"models": [{"name": "models/gemini-2.0-flash"}, {"name": "models/gemini-2.5-pro"}]},
                url=url,
            )
        raise AssertionError("Unexpected URL: {0}".format(url))

    monkeypatch.setattr(requests.Session, "request", fake_request)
    discovered = list_models(
        api_key="custom-proxy-key",
        base_url="https://unmarked-gemini-gateway.example.com",
        keyword="2.5",
    )
    assert discovered == ["gemini-2.5-pro"]
    assert __version__ == "1.0.1"


def test_no_proxy_and_custom_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 no_proxy=True 忽略系统/环境变量代理，以及自定义 proxies 配置生效。"""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")

    with AIBridge(api_key="sk-test", model="gpt-4o", no_proxy=True) as bot_direct:
        assert bot_direct.no_proxy is True
        sess = bot_direct.adapter._session
        assert sess.trust_env is False
        merged = sess.merge_environment_settings("https://api.openai.com/v1/chat/completions", {}, None, None, None)
        assert dict(merged["proxies"]) == {}

    with AIBridge(
        api_key="sk-test",
        model="gpt-4o",
        proxies={"https": "http://127.0.0.1:10809"},
    ) as bot_proxy:
        assert bot_proxy.adapter._session.proxies.get("https") == "http://127.0.0.1:10809"
