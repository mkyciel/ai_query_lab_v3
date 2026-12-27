from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

if __package__:
    from .project_paths import DOTENV_PATH, MODEL_CONFIG_PATH
else:
    from project_paths import DOTENV_PATH, MODEL_CONFIG_PATH


CHINESE_OUTPUT_INSTRUCTION = "请使用简体中文回答。代码、字段名和协议标识保留原文。"
JSON_QUOTE_INSTRUCTION = "请输出合法 JSON，使用英文双引号，字符串内的双引号请用反斜杠转义。"

MODEL_PROVIDER_PRESETS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "api_key_env": "AI_QUERY_LAB_API_KEY",
        "note": "可选模型：deepseek-v4-pro 或 deepseek-chat。",
    },
    "dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    "zhipu": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "api_key_env": "ZHIPUAI_API_KEY",
    },
    "moonshot": {
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "api_key_env": "MOONSHOT_API_KEY",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
    },
    "custom": {"base_url": "", "model": "", "api_key_env": "AI_QUERY_LAB_API_KEY"},
}

_DEFAULT_FIELDS = {
    "timeout_seconds": 45,
    "thinking_mode": "disabled",
    "embedding_model": "",
    "embedding_base_url": "",
    "embedding_api_key_env": "",
}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(.*)$")
_CONFIG_LOCK = RLock()


def _base_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        port = parts.port
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or any(character.isspace() for character in value)
                or port == 0):
            raise ValueError
    except ValueError:
        raise ValueError("模型接口地址必须是有效的 HTTP 或 HTTPS 地址") from None
    return value.rstrip("/")


def _base_origin(value: str) -> tuple:
    parts = urlsplit(value)
    default_port = {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname, parts.port or default_port


def _normalize_config(payload: dict, current: dict | None = None) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("模型配置必须是一个 JSON 对象")
    current = current or {}
    provider = payload.get("provider", current.get("provider", "deepseek"))
    if not isinstance(provider, str) or provider not in MODEL_PROVIDER_PRESETS:
        raise ValueError("模型服务商无效，请选择支持的服务商")
    preset = MODEL_PROVIDER_PRESETS[provider]
    config = {"provider": provider, **_DEFAULT_FIELDS}
    config.update({key: preset[key] for key in ("base_url", "model", "api_key_env")})
    if provider == current.get("provider"):
        config.update(current)
    config.update({key: payload[key] for key in config if key in payload})
    for key, value in config.items():
        if key == "timeout_seconds":
            try:
                if isinstance(value, bool):
                    raise ValueError
                timeout = float(value)
                if not math.isfinite(timeout) or timeout <= 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise ValueError("模型请求超时时间必须是有限的正数") from None
            config[key] = int(timeout) if timeout.is_integer() else timeout
        else:
            if not isinstance(value, str):
                raise ValueError("模型配置中的文本字段必须是字符串")
            config[key] = value.strip()
    if config["thinking_mode"] not in {"enabled", "disabled"}:
        raise ValueError("思考模式只能设为启用或停用")
    for key in ("api_key_env", "embedding_api_key_env"):
        if config[key] and not _ENV_NAME.fullmatch(config[key]):
            raise ValueError("密钥环境变量名只能使用英文字母、数字和下划线，且不能以数字开头")
    for key in ("base_url", "embedding_base_url"):
        if config[key]:
            config[key] = _base_url(config[key])
    return config


def load_config() -> dict:
    try:
        payload = json.loads(MODEL_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = {}
    except (OSError, ValueError):
        raise ValueError("无法读取模型配置，请检查配置文件是否为有效 JSON") from None
    return _normalize_config(payload)


def _dotenv_value(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        try:
            value, _ = json.JSONDecoder().raw_decode(raw)
            return value
        except ValueError:
            return ""
    if raw.startswith("'"):
        closing = raw.find("'", 1)
        return raw[1:closing] if closing >= 0 else ""
    return re.split(r"\s+#", raw, maxsplit=1)[0].rstrip() if not raw.startswith("#") else ""


def read_api_key_env(name) -> str:
    if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
        return ""
    secret = os.environ.get(name)
    if secret:
        return secret.strip()
    try:
        text = DOTENV_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        raise ValueError("无法读取本地密钥配置") from None
    for line in reversed(text.splitlines()):
        match = _ENV_LINE.fullmatch(line)
        if match and match[1] == name:
            return _dotenv_value(match[2]).strip()
    return ""


def mask_api_key(secret) -> str:
    return "********" if secret else ""


def config_status() -> dict:
    config = load_config()
    api_key = read_api_key_env(config["api_key_env"])
    embedding_key = read_api_key_env(config["embedding_api_key_env"])
    return {
        **config,
        "configured": bool(config["base_url"] and config["model"] and api_key),
        "api_key_present": bool(api_key),
        "api_key_masked": mask_api_key(api_key),
        "embedding_api_key_present": bool(embedding_key),
        "embedding_api_key_masked": mask_api_key(embedding_key),
    }


def _atomic_write(path: Path, text: str):
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _secret_overrides(payload: dict, config: dict) -> dict[str, str]:
    overrides = {}
    for field in ("api_key", "embedding_api_key"):
        value = payload.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or any(ord(character) < 32 for character in value):
            raise ValueError("API 密钥必须是单行文本")
        value = value.strip()
        if not value or value == mask_api_key(True):
            continue
        name = config[field + "_env"]
        if not name:
            raise ValueError("请为 API 密钥指定环境变量名")
        if name in overrides and overrides[name] != value:
            raise ValueError("同一个环境变量不能保存两个不同的 API 密钥")
        overrides[name] = value
    return overrides


def save_model_config(payload) -> dict:
    with _CONFIG_LOCK:
        current = load_config()
        config = _normalize_config(payload, current)
        if not config["base_url"] or not config["model"]:
            raise ValueError("请填写模型名称和接口地址")
        overrides = _secret_overrides(payload, config)
        key_env = config["api_key_env"]
        origin = _base_origin(config["base_url"])
        preset = MODEL_PROVIDER_PRESETS[config["provider"]]
        known_origin = (preset["base_url"] and key_env == preset["api_key_env"]
                        and origin == _base_origin(preset["base_url"]))
        if (origin != _base_origin(current["base_url"]) and not known_origin
                and key_env == current["api_key_env"]
                and key_env not in _secret_overrides({"api_key": payload.get("api_key")}, config)
                and read_api_key_env(key_env)):
            raise ValueError("更改模型接口地址时，请填写对应的新 API Key 或改用该地址专用的密钥环境变量。")
        serialized = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
        if any(
            secret == value or (len(secret) >= 8 and secret in value)
            for secret in overrides.values() for value in config.values() if isinstance(value, str)
        ):
            raise ValueError("模型配置字段不能包含 API 密钥")
        try:
            if overrides:
                try:
                    old_dotenv = DOTENV_PATH.read_text(encoding="utf-8")
                except FileNotFoundError:
                    old_dotenv = None
                lines = []
                for line in (old_dotenv or "").splitlines():
                    match = _ENV_LINE.fullmatch(line)
                    if not match or match[1] not in overrides:
                        lines.append(line)
                lines.extend(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in overrides.items())
                _atomic_write(DOTENV_PATH, "\n".join(lines) + "\n")
            try:
                _atomic_write(MODEL_CONFIG_PATH, serialized)
            except (OSError, UnicodeError):
                if overrides:
                    if old_dotenv is None:
                        DOTENV_PATH.unlink(missing_ok=True)
                    else:
                        _atomic_write(DOTENV_PATH, old_dotenv)
                raise
        except (OSError, UnicodeError):
            raise ValueError("无法保存模型配置，请检查本地目录权限") from None
        return config_status()


def test_model_connection(payload=None) -> dict:
    if __package__:
        from .llm_audit import request_chat_completion
    else:
        from llm_audit import request_chat_completion

    try:
        payload = {} if payload is None else payload
        saved = load_config()
        config = _normalize_config(payload, saved)
        key = _secret_overrides({"api_key": payload.get("api_key")}, config).get(config["api_key_env"])
        if not key and _base_origin(config["base_url"]) != _base_origin(saved["base_url"]):
            return {"ok": False, "message": "更改模型接口地址测试连通性时，请填写对应的新 API Key，系统不会将已保存的密钥发送到其他地址。"}
        if key:
            config["api_key"] = key
        request_chat_completion(
            [{"role": "user", "content": "请回复“连接成功”。"}],
            config=config,
            max_tokens=16,
        )
    except (RuntimeError, ValueError, OSError):
        return {"ok": False, "message": "模型连通测试失败，请检查接口地址、模型、密钥或网络"}
    return {"ok": True, "message": "模型连接成功"}


_JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n?(.*?)```", re.IGNORECASE | re.DOTALL)
_JSON_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])', re.DOTALL)
_JSON_CONTAINER_START = re.compile(r"[{\[]")
_WHITESPACE = re.compile(r"\s*")


def _repair_json_strings(text: str) -> str:
    output = []
    quote = None
    escaped = False
    for index, character in enumerate(text):
        if quote is None:
            if character in {'"', "“"}:
                quote = '"' if character == '"' else "”"
                character = '"'
        elif escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == quote:
            following = _WHITESPACE.match(text, index + 1).end()
            if following == len(text) or text[following] in ":,}]":
                quote = None
                character = '"'
            elif character == '"':
                character = '\\"'
        elif character == '"' and quote == "”":
            character = '\\"'
        elif ord(character) < 32:
            character = json.dumps(character)[1:-1]
        output.append(character)
    return "".join(output)


def parse_json_with_meta(text) -> tuple[object, dict]:
    if not isinstance(text, str):
        raise ValueError("模型返回的 JSON 必须是文本")
    source = text.lstrip("\ufeff").strip()
    steps = []
    fenced = _JSON_FENCE.search(source)
    if fenced:
        source = fenced[1].strip()
        steps.append("移除 Markdown 代码围栏")
    try:
        value = json.loads(source)
        return value, {"repaired": bool(steps), "repair_steps": steps}
    except ValueError:
        pass

    # 仅从最外层对象或数组开始解码，避免把损坏对象中的内层对象当作结果。
    start = _JSON_CONTAINER_START.search(source)
    if start is None:
        raise ValueError("无法解析模型返回的 JSON")
    candidate = source[start.start():]
    decoder = json.JSONDecoder()
    try:
        value, end = decoder.raw_decode(candidate)
    except ValueError:
        candidate = _repair_json_strings(candidate)
        candidate = _JSON_STRING_OR_TRAILING_COMMA.sub(
            lambda match: "" if match[0] == "," else match[0], candidate,
        )
        try:
            value, end = decoder.raw_decode(candidate)
        except ValueError:
            raise ValueError("无法解析模型返回的 JSON") from None
        steps.append("修复 JSON 引号、控制字符或尾随逗号")
    if start.start() or candidate[end:].strip():
        steps.append("从说明文字中提取 JSON")
    return value, {"repaired": bool(steps), "repair_steps": steps}


def parse_json(text):
    return parse_json_with_meta(text)[0]
