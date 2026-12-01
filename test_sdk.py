"""
AI Bridge 手动调用测试脚本（兼容 Python 3.7+）。

使用步骤：
1. 在下方【参数填写区】填入你的 BASE_URL、API_KEY、MODEL、PROMPT、FILES
2. 运行命令：uv run python test_sdk.py
"""

import sys
from typing import List

from aibx import AIBridge, APIError, list_models

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ==============================================================================
# 1. 参数填写区
# ==============================================================================

# 自定义中转站地址（如 "https://your-relay.com/v1"）；若直连官方留空 "" 即可
BASE_URL = ""

# 必填：你的 API Key
API_KEY = ""

# 必填：要调用的模型名称（如 "gpt-4o" / "claude-3-7-sonnet" / "gemini-2.0-flash"）
MODEL = ""

# 可选：内置供应商标识（"openai" / "gemini" / "anthropic" / "kimi" / "qwen" / "deepseek"），留空自动识别
VENDOR = ""

# 发送给模型的提示词
PROMPT = "请简要介绍这份文件的主要内容。"

# 本地文件路径列表（不传文件留空 [] 即可；Windows 路径建议保留 r 前缀）
FILES: List[str] = [
    # r"D:\path\to\sample.pdf",
    # r"D:\path\to\report.docx",
    # r"D:\path\to\data.xlsx",
    # r"D:\path\to\screenshot.png",
]

# 是否开启流式输出（True 逐字打印；False 一次性返回并打印 Token 统计）
STREAM = False


# ==============================================================================
# 2. 执行请求
# ==============================================================================


def main() -> None:
    if not API_KEY.strip() or not MODEL.strip():
        print("请先打开 test_sdk.py 填写 API_KEY 和 MODEL 后再运行。")
        return

    # 如需先查看当前 BASE_URL + API_KEY 支持哪些模型，可取消下一行注释：
    # print("可用模型列表:", list_models(api_key=API_KEY.strip(), base_url=BASE_URL.strip() or None, vendor=VENDOR.strip() or None))

    try:
        with AIBridge(
            api_key=API_KEY.strip(),
            model=MODEL.strip(),
            base_url=BASE_URL.strip() or None,
            vendor=VENDOR.strip() or None,
            timeout=120,
        ) as bot:
            print("------------------------------------------------------------")
            print("协议: {0} | 端点: {1} | 模型: {2}".format(bot.protocol, bot.base_url, bot.model))
            if FILES:
                print("附件: {0}".format(FILES))
            print("------------------------------------------------------------\n")

            if STREAM:
                for chunk in bot.chat(prompt=PROMPT, files=FILES or None, stream=True):
                    print(chunk, end="", flush=True)
                print()
            else:
                resp = bot.chat(prompt=PROMPT, files=FILES or None)
                print(resp.content)
                print("\n------------------------------------------------------------")
                print(
                    "Token 用量: 输入={0}, 输出={1}, 总计={2}".format(
                        resp.usage.prompt_tokens,
                        resp.usage.completion_tokens,
                        resp.usage.total_tokens,
                    )
                )

    except FileNotFoundError as err:
        print("[文件不存在] {0}".format(err))
    except ValueError as err:
        print("[参数错误] {0}".format(err))
    except APIError as err:
        print("[接口请求失败] HTTP {0}\n响应详情: {1}".format(err.status_code, err.response_body))


if __name__ == "__main__":
    main()
