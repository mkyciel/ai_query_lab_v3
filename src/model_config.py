from __future__ import annotations

import json
import math
import os
import re
import tempfile
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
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
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen3.5-4b:latest",
        "api_key_env": "",
        "note": "本机 Ollama 服务（无需 API 密钥；关闭思考模式时自动下发 reasoning_effort=none）。",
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
_PROFILE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_CONFIG_LOCK = RLock()
_OLLAMA_ORIGIN_ERROR = "本机 Ollama 服务仅允许回环地址（127.0.0.1 / localhost），如需访问远程接口请改选自定义服务商"
_KEY_ORIGIN_ERROR = "接口来源不同，请填写对应的新 API Key 或改用该地址专用的密钥环境变量。"


class EndpointPolicyError(ValueError):
    """模型地址或密钥绑定不符合请求策略。"""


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


def _origin_string(value: str) -> str:
    scheme, host, port = _base_origin(value)
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


def is_api_key_optional(provider: str, base_url: str) -> bool:
    try:
        return isinstance(base_url, str) and urlsplit(base_url).hostname in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _validate_ollama_address(config: dict):
    if config["provider"] == "ollama" and not is_api_key_optional(config["provider"], config["base_url"]):
        raise EndpointPolicyError(_OLLAMA_ORIGIN_ERROR)


def is_ollama_endpoint(provider: str, base_url: str) -> bool:
    if provider == "ollama":
        return True
    _, host, port = _base_origin(base_url)
    return host in _LOOPBACK_HOSTS and port == 11434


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
        config.update({key: current[key] for key in config if key in current})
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


def _read_config_file() -> dict:
    try:
        payload = json.loads(MODEL_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = {}
    except (OSError, ValueError):
        raise ValueError("无法读取模型配置，请检查配置文件是否为有效 JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("模型配置必须是一个 JSON 对象")
    return payload


def load_config() -> dict:
    with _CONFIG_LOCK:
        return _normalize_config(_read_config_file())


def _validate_profile_id(profile_id: str) -> str:
    if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
        raise ValueError("模型方案编号须为 1 至 64 位英文字母、数字、下划线或连字符")
    return profile_id


def _profile_name(name, config: dict) -> str:
    if not isinstance(name, str):
        raise ValueError("模型方案名称必须是文本")
    provider = {
        "deepseek": "DeepSeek", "dashscope": "阿里云百炼", "zhipu": "智谱", "moonshot": "月之暗面",
        "openai": "OpenAI", "ollama": "Ollama", "custom": "自定义",
    }[config["provider"]]
    return name.strip() or f'{provider} · {config["model"] or "未命名模型"}'


def _load_profiles() -> tuple[str, dict[str, dict], dict[str, str]]:
    payload = _read_config_file()
    entries = payload.get("profiles", [{**payload, "id": "default", "name": ""}])

    profiles = {}
    if not isinstance(entries, list) or not entries:
        raise ValueError("模型配置文件至少需要一个模型方案")
    for entry in entries:
        config = _normalize_config(entry)
        profile_id = _validate_profile_id(entry.get("id"))
        if profile_id in profiles:
            raise ValueError("模型配置文件中的方案编号不能重复")
        profiles[profile_id] = {"id": profile_id, "name": _profile_name(entry.get("name", ""), config), **config}
    active_id = payload.get("active_profile_id")
    if not isinstance(active_id, str) or active_id not in profiles:
        active_id = next(iter(profiles))

    key_origins = payload.get("key_origins", {})
    if not isinstance(key_origins, dict) or any(
        not _ENV_NAME.fullmatch(name) or not isinstance(origin, str) or not origin
        or origin != _origin_string(_base_url(origin))
        for name, origin in key_origins.items()
    ):
        raise ValueError("密钥环境变量的接口来源配置无效")
    for profile in profiles.values():
        for name, origin in _credential_origins(profile):
            key_origins.setdefault(name, origin)
    return active_id, profiles, key_origins


def _find_profile(profiles: dict[str, dict], profile_id: str) -> dict:
    profile = profiles.get(profile_id) if isinstance(profile_id, str) else None
    if profile is None:
        raise ValueError("未找到指定的模型配置方案")
    return profile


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


def _config_status(config: dict) -> dict:
    api_key = read_api_key_env(config["api_key_env"])
    embedding_key = read_api_key_env(config["embedding_api_key_env"])
    optional = is_api_key_optional(config["provider"], config["base_url"])
    return {
        **config,
        "configured": bool(config["base_url"] and config["model"] and (optional or api_key)),
        "api_key_optional": optional,
        "api_key_present": bool(api_key),
        "api_key_masked": mask_api_key(api_key),
        "embedding_api_key_present": bool(embedding_key),
        "embedding_api_key_masked": mask_api_key(embedding_key),
    }


def config_status() -> dict:
    with _CONFIG_LOCK:
        active_id, profiles, _ = _load_profiles()
        statuses = [
            {**_config_status(profile), "active": profile_id == active_id}
            for profile_id, profile in profiles.items()
        ]
        active = next(profile for profile in statuses if profile["active"])
        return {
            **{key: value for key, value in active.items() if key not in {"id", "name", "active"}},
            "active_profile_id": active_id,
            "active_profile_name": active["name"],
            "profiles": statuses,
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
        value = _provided_key(payload.get(field))
        if not value:
            continue
        name = config[field + "_env"]
        if not name:
            raise ValueError("请为 API 密钥指定环境变量名")
        if name in overrides and overrides[name] != value:
            raise ValueError("同一个环境变量不能保存两个不同的 API 密钥")
        overrides[name] = value
    return overrides


def _provided_key(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or any(ord(character) < 32 for character in value):
        raise ValueError("API 密钥必须是单行文本")
    value = value.strip()
    return "" if value == mask_api_key(True) else value


def _write_profiles(
    active_id: str, profiles: dict[str, dict], key_origins: dict[str, str],
    overrides: dict[str, str] | None = None,
) -> dict:
    config = {
        **_normalize_config(profiles[active_id]),
        "active_profile_id": active_id,
        "profiles": list(profiles.values()),
        "key_origins": key_origins,
    }
    serialized = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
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
    # 启动时注入的环境变量优先于 .env，保存成功后同步本进程的值。
    for name, value in (overrides or {}).items():
        if name in os.environ:
            os.environ[name] = value
    return config_status()


def _credential_origins(config: dict):
    for prefix in ("", "embedding_"):
        name, url = config.get(prefix + "api_key_env"), config.get(prefix + "base_url")
        if name and url:
            yield name, _origin_string(url)


_PRESET_KEY_ORIGINS = dict(
    entry for preset in MODEL_PROVIDER_PRESETS.values() for entry in _credential_origins(preset)
)


def _key_origin_differs(name: str, origin: str, key_origins: dict[str, str]) -> bool:
    bound_origin = key_origins.get(name, _PRESET_KEY_ORIGINS.get(name))
    return bound_origin is not None and bound_origin != origin


def _resolve_request_key(config: dict, explicit_key: str, key_origins: dict[str, str]) -> str:
    name, url = config["api_key_env"], config["base_url"]
    saved_key = read_api_key_env(name)
    if url and _key_origin_differs(name, _origin_string(url), key_origins):
        if explicit_key and explicit_key != saved_key:
            return explicit_key
        if not explicit_key and is_api_key_optional(config["provider"], url):
            return ""
        raise EndpointPolicyError(_KEY_ORIGIN_ERROR)
    return explicit_key or saved_key


def resolve_request_api_key(config: dict, explicit_key: str) -> str:
    _validate_ollama_address(config)
    with _CONFIG_LOCK:
        _, _, key_origins = _load_profiles()
        return _resolve_request_key(config, explicit_key, key_origins)


def _bind_profile_credentials(config: dict, other_profiles: list[dict], key_origins: dict, overrides: dict):
    credentials = list(_credential_origins(config))
    in_use = credentials + [entry for profile in other_profiles for entry in _credential_origins(profile)]
    for name, origin in credentials:
        if any(name == other_name and origin != other_origin for other_name, other_origin in in_use):
            raise EndpointPolicyError("不同接口来源的模型方案，请使用各自专用的密钥环境变量。")
        if _key_origin_differs(name, origin, key_origins):
            new_key = overrides.get(name)
            if not new_key or new_key == read_api_key_env(name):
                raise EndpointPolicyError(_KEY_ORIGIN_ERROR)
        key_origins[name] = origin


def _unique_profile_id(config: dict, profiles: dict[str, dict]) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", f'{config["provider"]}-{config["model"]}').rstrip("-")
    profile_id = slug[:64]
    index = 2
    while profile_id in profiles:
        suffix = f"-{index}"
        profile_id = slug[:64 - len(suffix)] + suffix
        index += 1
    return profile_id


def _save_profile(
    payload: dict, active_id: str, profiles: dict[str, dict], key_origins: dict[str, str],
    profile_id: str | None, activate: bool,
) -> dict:
    current = profiles.get(profile_id)
    config = _normalize_config(payload, current)
    _validate_ollama_address(config)
    if not config["base_url"] or not config["model"]:
        raise ValueError("请填写模型名称和接口地址")
    if "api_key_env" not in payload and not _provided_key(payload.get("api_key")):
        provider, url = config["provider"], config["base_url"]
        preset_url = MODEL_PROVIDER_PRESETS[provider]["base_url"]
        if (is_api_key_optional(provider, url)
                and (current is None or _base_origin(url) != _base_origin(current["base_url"]))):
            config["api_key_env"] = ""
        elif (current is not None and provider != current["provider"]
              and preset_url and _base_origin(url) == _base_origin(preset_url)
              and _key_origin_differs(config["api_key_env"], _origin_string(url), key_origins)):
            # 切回预设时允许先保存接口设置，再为该接口配置专用密钥。
            config["api_key_env"] = ""
    if profile_id is None:
        profile_id = _unique_profile_id(config, profiles)
    overrides = _secret_overrides(payload, config)
    others = [profile for key, profile in profiles.items() if key != profile_id]
    _bind_profile_credentials(config, others, key_origins, overrides)
    name = current["name"] if current else ""
    if current is not None and name == _profile_name("", current):
        name = ""
    name = _profile_name(payload.get("name", name), config)
    profile = {"id": profile_id, "name": name, **config}
    secrets = set(overrides.values())
    for entry in [profile, *profiles.values()]:
        secrets.update(read_api_key_env(entry[field]) for field in ("api_key_env", "embedding_api_key_env"))
    if any(
        secret and (secret == value or (len(secret) >= 8 and secret in value))
        for secret in secrets for entry in [profile, *others]
        for value in entry.values() if isinstance(value, str)
    ):
        raise ValueError("模型配置字段不能包含 API 密钥")
    profiles[profile_id] = profile
    return _write_profiles(profile_id if activate else active_id, profiles, key_origins, overrides)


def save_model_profile(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("模型配置必须是一个 JSON 对象")
    profile_id = _validate_profile_id(payload["id"]) if "id" in payload else None
    activate = payload.get("activate", True)
    if not isinstance(activate, bool):
        raise ValueError("是否激活模型方案必须是布尔值")
    with _CONFIG_LOCK:
        active_id, profiles, key_origins = _load_profiles()
        return _save_profile(payload, active_id, profiles, key_origins, profile_id, activate)


def save_model_config(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("模型配置必须是一个 JSON 对象")
    with _CONFIG_LOCK:
        active_id, profiles, key_origins = _load_profiles()
        profile_id = payload.get("profile_id", active_id)
        _find_profile(profiles, profile_id)
        return _save_profile(payload, active_id, profiles, key_origins, profile_id, False)


def switch_model_profile(profile_id: str) -> dict:
    with _CONFIG_LOCK:
        _, profiles, key_origins = _load_profiles()
        _validate_ollama_address(_find_profile(profiles, profile_id))
        return _write_profiles(profile_id, profiles, key_origins)


def delete_model_profile(profile_id: str) -> dict:
    with _CONFIG_LOCK:
        active_id, profiles, key_origins = _load_profiles()
        _find_profile(profiles, profile_id)
        if len(profiles) == 1:
            raise ValueError("至少保留一个模型配置方案")
        del profiles[profile_id]
        if profile_id == active_id:
            active_id = next(iter(profiles))
        return _write_profiles(active_id, profiles, key_origins)


def discover_ollama_models(base_url: str = "http://127.0.0.1:11434") -> dict:
    result = {"ok": False, "base_url": "", "models": []}
    try:
        if not isinstance(base_url, str):
            raise ValueError
        parts = urlsplit(_base_url(base_url))
        if parts.hostname not in _LOOPBACK_HOSTS:
            raise ValueError
    except (TypeError, ValueError):
        return {**result, "message": "Ollama 模型发现仅支持有效的本机回环地址"}

    host = f"[{parts.hostname}]" if parts.hostname == "::1" else parts.hostname
    authority = host if parts.port is None else f"{host}:{parts.port}"
    result["base_url"] = f"{parts.scheme}://{authority}/v1"
    connection = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    try:
        # 直接请求本机服务，避免使用系统代理或跟随服务端重定向。
        with closing(connection(parts.hostname, parts.port, timeout=2)) as client:
            client.request("GET", "/api/tags")
            with client.getresponse() as response:
                if response.status != 200:
                    return {**result, "message": "Ollama 服务未能返回模型列表，请检查本机服务地址"}
                payload = json.loads(response.read())
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            raise ValueError
    except (OSError, HTTPException, ValueError, RecursionError):
        return {**result, "message": "无法获取 Ollama 模型列表，请确认本机 Ollama 服务正在运行"}
    return {
        **result, "ok": True,
        "models": [item["name"] for item in models if isinstance(item, dict) and isinstance(item.get("name"), str)],
        "message": "已获取 Ollama 模型列表",
    }


def test_model_connection(payload=None) -> dict:
    if __package__:
        from .llm_audit import request_chat_completion
    else:
        from llm_audit import request_chat_completion

    try:
        payload = {} if payload is None else payload
        if not isinstance(payload, dict):
            raise ValueError("模型配置必须是一个 JSON 对象")
        with _CONFIG_LOCK:
            active_id, profiles, key_origins = _load_profiles()
            profile_id = payload.get("profile_id", active_id)
            saved = _find_profile(profiles, profile_id)
            config = _normalize_config(payload, saved)
            _validate_ollama_address(config)
            key = _resolve_request_key(config, _provided_key(payload.get("api_key")), key_origins)
            if key:
                config["api_key"] = key
            else:
                config["api_key_env"] = ""
        request_chat_completion(
            [{"role": "user", "content": "请回复“连接成功”。"}],
            config=config,
            max_tokens=32,
        )
    except EndpointPolicyError as error:
        return {"ok": False, "message": str(error)}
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
