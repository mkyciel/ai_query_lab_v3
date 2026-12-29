from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from http.client import HTTPException
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

if __package__:
    from .model_config import (
        EndpointPolicyError, _normalize_config, is_api_key_optional, is_ollama_endpoint,
        load_config, read_api_key_env, resolve_request_api_key,
    )
    from .project_paths import LLM_LOGS_DIR
else:
    from model_config import (
        EndpointPolicyError, _normalize_config, is_api_key_optional, is_ollama_endpoint,
        load_config, read_api_key_env, resolve_request_api_key,
    )
    from project_paths import LLM_LOGS_DIR


class ChatCompletionCancelled(RuntimeError):
    """模型请求已取消。"""


class _ChatCompletionError(RuntimeError):
    """模型请求失败。"""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SUPPRESS_DISK = ContextVar("suppress_llm_audit_disk", default=False)
_CAPTURED_CALLS = ContextVar("captured_llm_calls", default=())
_PROMPT_SECTIONS = ContextVar("llm_prompt_sections", default=())
_TRACE_ID = ContextVar("llm_trace_id", default=None)
_CANCEL_EVENTS = ContextVar("llm_cancel_events", default=())
_LOG_LOCK = Lock()
_SECRET_FIELDS = frozenset({"authorization", "proxy_authorization", "api_key", "apikey", "embedding_api_key", "x_api_key", "access_token"})
_BEARER_VALUE = re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]+")


@contextmanager
def associate_flow_trace(trace_id):
    token = _TRACE_ID.set(trace_id)
    try:
        yield
    finally:
        _TRACE_ID.reset(token)


@contextmanager
def suppress_audit_disk_logging():
    token = _SUPPRESS_DISK.set(True)
    try:
        yield
    finally:
        _SUPPRESS_DISK.reset(token)


@contextmanager
def capture_llm_calls():
    calls = []
    token = _CAPTURED_CALLS.set((*_CAPTURED_CALLS.get(), calls))
    try:
        yield calls
    finally:
        _CAPTURED_CALLS.reset(token)


@contextmanager
def capture_prompt_sections(source, sections):
    token = _PROMPT_SECTIONS.set((*_PROMPT_SECTIONS.get(), {"source": source, "sections": sections}))
    try:
        yield
    finally:
        _PROMPT_SECTIONS.reset(token)


@contextmanager
def cancel_chat_requests_on(cancel_event):
    token = _CANCEL_EVENTS.set((*_CANCEL_EVENTS.get(), cancel_event))
    try:
        yield
    finally:
        _CANCEL_EVENTS.reset(token)


def _redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "********")
        return _BEARER_VALUE.sub("Bearer ********", value)
    if isinstance(value, (tuple, list)):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            _redact(key, secrets): (
                "********" if isinstance(key, str) and key.casefold().replace("-", "_") in _SECRET_FIELDS
                else _redact(item, secrets)
            )
            for key, item in value.items()
        }
    return value


def _request_secrets(config):
    secrets = (
        config.get("api_key"), config.get("embedding_api_key"),
        read_api_key_env(config.get("api_key_env")),
        read_api_key_env(config.get("embedding_api_key_env")),
    )
    return tuple(sorted({key for key in secrets if isinstance(key, str) and key}, key=len, reverse=True))


def _raise_if_cancelled(events):
    if any(event.is_set() for event in events):
        raise ChatCompletionCancelled("模型请求已取消")


def _wait_for_retry(delay, events):
    if not events:
        sleep(delay)
        return
    deadline = monotonic() + delay
    while (remaining := deadline - monotonic()) > 0:
        _raise_if_cancelled(events)
        events[0].wait(min(remaining, 0.05))
    _raise_if_cancelled(events)


def _read_response(request, timeout, events, *, ollama=False):
    def read():
        _raise_if_cancelled(events)
        open_request = build_opener(ProxyHandler({}), _NoRedirect()).open if ollama else urlopen
        with open_request(request, timeout=timeout) as response:
            _raise_if_cancelled(events)
            return response.read()

    if not events:
        return read()
    result = Queue(maxsize=1)

    def run():
        try:
            result.put((read(), None))
        except Exception as error:
            result.put((None, error))

    Thread(target=run, daemon=True, name="llm-http").start()
    while True:
        _raise_if_cancelled(events)
        try:
            data, error = result.get(timeout=0.05)
        except Empty:
            continue
        _raise_if_cancelled(events)
        if error is not None:
            raise error
        return data


def _parameter_unsupported(detail: str, parameter: str) -> bool:
    return parameter in detail and any(hint in detail for hint in (
        "not support", "unsupported", "unknown", "unrecognized", "not allowed",
        "unexpected", "extra inputs", "extra_forbidden", "not permitted", "不支持", "未知",
    ))


def _thinking_unsupported(detail: str) -> bool:
    return _parameter_unsupported(detail, "thinking")


def _parse_completion(response: bytes, model: str) -> dict:
    try:
        payload = json.loads(response)
        choice = payload["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict):
            raise TypeError
    except (ValueError, TypeError, KeyError, IndexError):
        raise _ChatCompletionError("模型接口返回的响应格式无效") from None

    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part["text"] for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    reasoning = message.get("reasoning_content", message.get("reasoning"))
    tool_calls = message.get("tool_calls")
    usage = payload.get("usage")
    finish_reason = choice.get("finish_reason")
    return {
        "content": content if isinstance(content, str) else "",
        "reasoning_content": reasoning if isinstance(reasoning, str) else None,
        "tool_calls": [call for call in tool_calls if isinstance(call, dict)] if isinstance(tool_calls, list) else [],
        "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
        "usage": usage if isinstance(usage, dict) else {},
        "model": payload.get("model") if isinstance(payload.get("model"), str) else model,
        "raw_message": message,
    }


def request_chat_completion(
    messages, *, config=None, tools=None, tool_choice=None, response_format=None,
    thinking_mode=None, max_tokens=None, temperature=0, cancel_event=None,
) -> dict:
    events = _CANCEL_EVENTS.get()
    if cancel_event is not None:
        events = (*events, cancel_event)
    _raise_if_cancelled(events)
    supplied = load_config() if config is None else config
    settings = _normalize_config(supplied)
    base_url, model = settings["base_url"], settings["model"]
    loopback = is_api_key_optional(settings["provider"], base_url)
    try:
        key = resolve_request_api_key(settings, supplied.get("api_key") or "")
    except EndpointPolicyError as error:
        raise _ChatCompletionError(str(error)) from None
    if not base_url or not model:
        raise _ChatCompletionError("请先配置模型名称和接口地址")
    if (not isinstance(key, str) or not key.isascii()
            or any(ord(character) < 33 or ord(character) == 127 for character in key)
            or (not key and not loopback)):
        raise _ChatCompletionError("请先配置有效的模型 API 密钥")
    endpoint = base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"
    mode = settings["thinking_mode"] if thinking_mode is None else thinking_mode
    body = {"model": model, "messages": messages, "temperature": temperature}
    for name, value in (
        ("tools", tools), ("tool_choice", tool_choice), ("response_format", response_format),
        ("max_tokens", max_tokens),
    ):
        if value is not None:
            body[name] = value
    ollama = is_ollama_endpoint(settings["provider"], base_url)
    if ollama:
        if mode == "disabled":
            body["reasoning_effort"] = "none"
    elif mode in {"enabled", "disabled"}:
        body["thinking"] = {"type": mode}

    retries = 0
    while True:
        _raise_if_cancelled(events)
        try:
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise _ChatCompletionError("无法将模型请求编码为 JSON") from None
        request = Request(endpoint, data=data, headers={"Content-Type": "application/json"}, method="POST")
        if key:
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        try:
            response = _read_response(request, settings["timeout_seconds"], events, ollama=ollama)
            _raise_if_cancelled(events)
            secrets = _request_secrets({**settings, **supplied, "api_key": key})
            return _redact(_parse_completion(response, model), secrets)
        except HTTPError as error:
            status = error.code
            try:
                detail = error.read(8192).decode("utf-8", errors="replace").casefold() if status in {400, 422} else ""
            except OSError:
                detail = ""
            finally:
                error.close()
            _raise_if_cancelled(events)
            if "thinking" in body and _thinking_unsupported(detail):
                del body["thinking"]
                continue
            if "reasoning_effort" in body and _parameter_unsupported(detail, "reasoning_effort"):
                del body["reasoning_effort"]
                continue
            if retries >= 2 or not (status == 429 or 500 <= status < 600):
                raise _ChatCompletionError(f"模型接口请求失败（HTTP {status}）") from None
            _wait_for_retry(0.25 * 2 ** retries, events)
            retries += 1
        except TimeoutError:
            _raise_if_cancelled(events)
            raise _ChatCompletionError("模型接口请求超时") from None
        except OverflowError:
            raise _ChatCompletionError("模型接口超时时间超出系统支持范围") from None
        except URLError as error:
            _raise_if_cancelled(events)
            if isinstance(error.reason, TimeoutError):
                raise _ChatCompletionError("模型接口请求超时") from None
            raise _ChatCompletionError("无法连接模型接口，请检查接口地址和网络") from None
        except (OSError, HTTPException):
            _raise_if_cancelled(events)
            raise _ChatCompletionError("读取模型接口响应时网络中断") from None


def _tool_call_summary(tool_calls):
    summary = []
    for tool_call in tool_calls:
        function = tool_call.get("function")
        summary.append({
            "id": tool_call.get("id"),
            "type": tool_call.get("type"),
            "name": function.get("name") if isinstance(function, dict) else None,
        })
    return summary


def _write_log(entry, day):
    line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"
    with _LOG_LOCK:
        LLM_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        path = LLM_LOGS_DIR / f"{day}.jsonl"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write(line)


def call_llm_audited(
    stage: str, question: str, messages: list[dict], *, config=None, tools=None,
    tool_choice=None, response_format=None, thinking_mode=None, max_tokens=None, temperature=0,
) -> dict:
    started = monotonic()
    timestamp = datetime.now().astimezone()
    entry = {
        "timestamp": timestamp.isoformat(timespec="milliseconds"),
        "stage": stage,
        "status": "error",
        "status_label": "失败",
        "model": "",
        "usage": {},
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
        "tool_calls": [],
    }
    if trace_id := _TRACE_ID.get():
        entry["trace_id"] = trace_id
    secrets = ()
    try:
        settings = load_config() if config is None else config
        secrets = _request_secrets(settings)
        entry["model"] = settings.get("model", "")
        result = request_chat_completion(
            messages, config=settings, tools=tools, tool_choice=tool_choice, response_format=response_format,
            thinking_mode=thinking_mode, max_tokens=max_tokens, temperature=temperature,
        )
        usage = result["usage"]
        details = usage.get("completion_tokens_details")
        reasoning_tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
        entry.update(
            status="success", status_label="成功", model=result["model"],
            usage=usage,
            prompt_tokens=usage.get("prompt_tokens") or 0,
            completion_tokens=usage.get("completion_tokens") or 0,
            total_tokens=usage.get("total_tokens") or 0,
            reasoning_tokens=reasoning_tokens if reasoning_tokens is not None else usage.get("reasoning_tokens") or 0,
            tool_calls=_tool_call_summary(result["tool_calls"]),
        )
        return result
    except ChatCompletionCancelled:
        entry.update(status="cancelled", status_label="已取消", error="模型请求已取消")
        raise
    except (_ChatCompletionError, ValueError) as error:
        entry["error"] = str(error)
        raise
    finally:
        entry["elapsed_ms"] = int((monotonic() - started) * 1000)
        safe_entry = _redact(entry, secrets)
        if not _SUPPRESS_DISK.get():
            try:
                _write_log(safe_entry, timestamp.date().isoformat())
            except (OSError, ValueError, TypeError):
                safe_entry["audit_error"] = "无法写入模型调用审计日志"
        if _CAPTURED_CALLS.get():
            captured = {
                **safe_entry,
                **_redact({"question": question, "prompt_sections": _PROMPT_SECTIONS.get()}, secrets),
            }
            for calls in _CAPTURED_CALLS.get():
                calls.append(captured)


def read_recent_llm_logs(limit=100, *, stage=None, status=None) -> list[dict]:
    if not isinstance(limit, int) or limit <= 0:
        return []
    selected = []
    for path in sorted(LLM_LOGS_DIR.glob("????-??-??.jsonl"), reverse=True):
        with _LOG_LOCK:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
        for line in reversed(lines):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            if stage is not None and record.get("stage") != stage:
                continue
            if status is not None and record.get("status") != status:
                continue
            selected.append(record)
            if len(selected) == limit:
                return selected
    return selected
