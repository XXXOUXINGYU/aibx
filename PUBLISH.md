# 发布到 PyPI 教程（使用 uv）

## 1. 检查版本号

发布前确认以下两处版本号一致并已递增：
- `pyproject.toml` 中的 `version = "2.0.0"`
- `src/aib/__init__.py` 中的 `__version__ = "2.0.0"`

## 2. 运行测试与构建包

```powershell
# 运行单元测试（含 Python 3.7 语法兼容性校验）
uv run --extra dev pytest

# 清理旧构建产物并打包
if (Test-Path dist) { Remove-Item -Recurse -Force dist }
uv build
```

构建成功后会在 `dist/` 目录生成跨 Python 3.7+ 通用的纯 Python Wheel 包：
- `dist/ai2_abridge-2.0.0-py3-none-any.whl`
- `dist/ai2_abridge-2.0.0.tar.gz`

## 3. 上传发布

```powershell
# 方式一：直接传入 Token
uv publish --token pypi-你的PyPI-Token

# 方式二：通过环境变量
$env:UV_PUBLISH_TOKEN = "pypi-你的PyPI-Token"
uv publish
```

## 4. 在其他项目（含 Python 3.7 环境）中安装使用

```bash
pip install ai2-Abridge
```

```python
from aib import AIBridge

bot = AIBridge(
    api_key="sk-...",
    model="gpt-4o",
    base_url="https://your-relay.com/v1",  # 不填则走默认官方地址
)
print(bot.chat("Hello!").content)
```
