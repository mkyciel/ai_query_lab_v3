import json
import os
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPHandler
from urllib.response import addinfourl
from unittest.mock import Mock, patch

import app
import llm_audit
import model_config


class IsolatedModelConfigTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "model_provider.json"
        self.dotenv = self.root / ".env"
        for fixture in (
            patch.object(model_config, "MODEL_CONFIG_PATH", self.config),
            patch.object(model_config, "DOTENV_PATH", self.dotenv),
            patch.dict(os.environ, {}, clear=True),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)


class ModelProfilesTests(IsolatedModelConfigTest):
    def test_flat_config_becomes_default_profile_on_first_write(self):
        flat = {
            "provider": "custom", "model": "旧模型", "base_url": "https://model.example/v1",
            "api_key_env": "PROFILE_TOKEN", "embedding_model": "示例向量模型", "timeout_seconds": 3.5,
        }
        self.config.write_text(json.dumps(flat, ensure_ascii=False), encoding="utf-8")
        self.dotenv.write_text("PROFILE_TOKEN=sample-profile-token\n", encoding="utf-8")
        status = model_config.config_status()
        self.assertEqual(status["active_profile_id"], "default")
        self.assertEqual(status["active_profile_name"], "自定义 · 旧模型")
        self.assertTrue(status["configured"])
        self.assertFalse(status["api_key_optional"])
        self.assertEqual(status["api_key_masked"], "********")
        self.assertEqual(status["profiles"][0]["embedding_model"], flat["embedding_model"])
        self.assertTrue(status["profiles"][0]["active"])
        self.assertEqual(json.loads(self.config.read_text()), flat)

        status = model_config.save_model_config({"model": "更新后的模型"})
        self.assertEqual(status["active_profile_name"], "自定义 · 更新后的模型")
        raw = json.loads(self.config.read_text())
        self.assertEqual(raw["active_profile_id"], "default")
        self.assertEqual(raw["model"], "更新后的模型")
        self.assertEqual(raw["profiles"][0]["model"], raw["model"])
        self.assertEqual(raw["profiles"][0]["timeout_seconds"], 3.5)
        self.assertNotIn("sample-profile-token", repr(raw))

    def test_create_update_switch_and_delete_profiles(self):
        status = model_config.save_model_profile({
            "provider": "ollama", "id": "_local-1", "name": "本机小模型", "activate": False,
        })
        self.assertEqual(status["active_profile_id"], "default")
        local = status["profiles"][1]
        self.assertEqual(local["id"], "_local-1")
        self.assertTrue(local["configured"])
        self.assertTrue(local["api_key_optional"])
        self.assertFalse(local["api_key_present"])

        status = model_config.save_model_config({"profile_id": "_local-1", "thinking_mode": "enabled"})
        self.assertEqual(status["active_profile_id"], "default")
        self.assertEqual(status["profiles"][1]["thinking_mode"], "enabled")

        status = model_config.switch_model_profile("_local-1")
        self.assertEqual(status["active_profile_name"], "本机小模型")
        self.assertEqual(status["model"], "qwen3.5-4b:latest")
        self.assertEqual(model_config.load_config()["thinking_mode"], "enabled")
        status = model_config.save_model_profile({"id": "_local-1", "name": "本机开发模型", "timeout_seconds": 12})
        self.assertEqual(status["active_profile_name"], "本机开发模型")
        self.assertEqual(json.loads(self.config.read_text())["timeout_seconds"], 12)

        status = model_config.save_model_profile({"provider": "ollama"})
        self.assertEqual(status["active_profile_id"], "ollama-qwen3-5-4b-latest")
        status = model_config.save_model_profile({"provider": "ollama"})
        self.assertEqual(status["active_profile_id"], "ollama-qwen3-5-4b-latest-2")
        status = model_config.delete_model_profile("_local-1")
        self.assertEqual(status["active_profile_id"], "ollama-qwen3-5-4b-latest-2")
        status = model_config.delete_model_profile(status["active_profile_id"])
        self.assertEqual(status["active_profile_id"], "default")
        status = model_config.delete_model_profile("ollama-qwen3-5-4b-latest")
        self.assertEqual([entry["id"] for entry in status["profiles"]], ["default"])

        original = self.config.read_bytes()
        with self.assertRaisesRegex(ValueError, "至少保留一个模型配置方案"):
            model_config.delete_model_profile("default")
        for operation in (model_config.switch_model_profile, model_config.delete_model_profile):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(ValueError, "未找到指定的模型配置方案"):
                operation("missing")
        with self.assertRaisesRegex(ValueError, "模型方案编号"):
            model_config.save_model_profile({"id": "../local"})
        self.assertEqual(self.config.read_bytes(), original)

    def test_concurrent_creates_generate_unique_ids_without_losing_profiles(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(model_config.save_model_profile, [{"provider": "ollama", "activate": False}] * 8))
        status = model_config.config_status()
        self.assertEqual(status["active_profile_id"], "default")
        self.assertEqual(len({profile["id"] for profile in status["profiles"]}), 9)

    def test_keys_are_bound_to_each_profile_origin(self):
        old_key, new_key = "sample-profile-one-secret", "sample-profile-two-secret"
        model_config.save_model_config({
            "provider": "custom", "base_url": "https://model.example/v1", "model": "版一",
            "api_key_env": "FIRST_TOKEN", "api_key": old_key,
        })
        model_config.save_model_profile({
            "id": "same-origin", "provider": "custom", "base_url": "https://MODEL.example:443/v2", "model": "版二",
            "api_key_env": "FIRST_TOKEN", "activate": False,
        })
        with self.assertRaisesRegex(ValueError, "专用"):
            model_config.save_model_profile({"id": "same-origin", "base_url": "https://other.example/v1", "api_key": new_key})
        with self.assertRaisesRegex(ValueError, "专用"):
            model_config.save_model_profile({
                "id": "other", "provider": "custom", "base_url": "https://other.example/v1",
                "model": "版三", "api_key_env": "FIRST_TOKEN",
            })
        status = model_config.save_model_profile({
            "id": "same-origin", "base_url": "https://other.example/v1", "api_key_env": "SECOND_TOKEN",
            "api_key": new_key, "activate": False,
        })
        self.assertEqual(model_config.read_api_key_env("FIRST_TOKEN"), old_key)
        self.assertEqual(model_config.read_api_key_env("SECOND_TOKEN"), new_key)
        for secret in (old_key, new_key):
            self.assertNotIn(secret, repr(status))
            self.assertNotIn(secret, self.config.read_text())
        with self.assertRaisesRegex(ValueError, "专用"):
            model_config.save_model_config({"base_url": "https://third.example/v1"})
        with self.assertRaisesRegex(ValueError, "配置字段不能包含 API 密钥"):
            model_config.save_model_profile({"id": "same-origin", "name": "示例 " + old_key})

        with patch.object(llm_audit, "request_chat_completion") as request:
            self.assertTrue(model_config.test_model_connection({"profile_id": "same-origin"})["ok"])
            self.assertEqual(request.call_args.kwargs["config"]["api_key"], new_key)
            self.assertEqual(request.call_args.kwargs["max_tokens"], 32)
            request.reset_mock()
            self.assertFalse(model_config.test_model_connection({"base_url": "https://third.example/v1"})["ok"])
            request.assert_not_called()
            self.assertTrue(model_config.test_model_connection({"base_url": "http://localhost:11434/v1"})["ok"])
            self.assertEqual(request.call_args.kwargs["config"]["api_key_env"], "")
            self.assertNotIn("api_key", request.call_args.kwargs["config"])
        self.assertEqual(model_config.config_status()["active_profile_id"], "default")

    def test_new_loopback_profile_does_not_inherit_the_cloud_key(self):
        model_config.save_model_config({"api_key": "sample-cloud-key"})
        status = model_config.save_model_profile({
            "provider": "custom", "base_url": "http://LOCALHOST:11434/v1", "model": "本机模型",
        })
        self.assertTrue(status["configured"])
        self.assertTrue(status["api_key_optional"])
        self.assertEqual(status["api_key_env"], "")
        self.assertFalse(status["api_key_present"])
        self.assertTrue(status["profiles"][0]["api_key_present"])

    def test_deleted_profile_keeps_key_bound_including_after_legacy_migration(self):
        old_key = "sample-deleted-profile-key"
        original = {
            "id": "old", "provider": "custom", "base_url": "https://OLD.example/v1",
            "model": "旧模型", "api_key_env": "DELETED_TOKEN",
        }
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.config.unlink(missing_ok=True)
                model_config.save_model_profile({**original, "api_key": old_key})
                if legacy:
                    raw = json.loads(self.config.read_text())
                    raw.pop("key_origins", None)
                    self.config.write_text(json.dumps(raw), encoding="utf-8")
                model_config.delete_model_profile("old")
                raw = json.loads(self.config.read_text())
                self.assertEqual(raw.get("key_origins", {}).get("DELETED_TOKEN"), "https://old.example:443")
                self.assertNotIn(old_key, self.config.read_text())

                changed = {**original, "base_url": "https://new.example/v1"}
                with self.assertRaisesRegex(ValueError, "新 API Key"):
                    model_config.save_model_profile(changed)
                with self.assertRaisesRegex(ValueError, "新 API Key"):
                    model_config.save_model_config({k: v for k, v in changed.items() if k != "id"})
                with patch.object(llm_audit, "_read_response") as send:
                    result = model_config.test_model_connection(changed)
                    self.assertFalse(result["ok"])
                    self.assertIn("新 API Key", result["message"])
                    for config in (changed, {**changed, "api_key": old_key}):
                        with self.assertRaisesRegex(RuntimeError, "新 API Key"):
                            llm_audit.request_chat_completion([], config=config)
                    send.assert_not_called()

                with patch.object(llm_audit, "_read_response") as send:
                    send.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
                    self.assertTrue(model_config.test_model_connection(original)["ok"])
                    self.assertEqual(send.call_args.args[0].get_header("Authorization"), f"Bearer {old_key}")
                model_config.save_model_profile({**changed, "api_key": "sample-rotated-profile-key"})
                self.assertEqual(json.loads(self.config.read_text())["key_origins"]["DELETED_TOKEN"],
                                 "https://new.example:443")

    def test_legacy_deepseek_key_is_usable_at_preset_origin(self):
        preset = model_config.MODEL_PROVIDER_PRESETS["deepseek"]
        self.config.write_text(json.dumps({"model": "deepseek-chat"}), encoding="utf-8")
        self.dotenv.write_text(f'{preset["api_key_env"]}=sample-legacy-deepseek-key\n', encoding="utf-8")
        with patch.object(llm_audit, "_read_response") as send:
            send.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
            self.assertEqual(llm_audit.request_chat_completion([])["content"], "OK")
            self.assertTrue(model_config.test_model_connection()["ok"])
            self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer sample-legacy-deepseek-key")
        model_config.save_model_config({"thinking_mode": "enabled"})
        self.assertEqual(json.loads(self.config.read_text())["key_origins"][preset["api_key_env"]],
                         "https://api.deepseek.com:443")

    def test_switching_to_preset_does_not_attach_a_key_bound_to_custom_origin(self):
        saved = model_config.save_model_config({
            "provider": "custom", "base_url": "https://custom.example/v1",
            "model": "自定义模型", "api_key": "sample-custom-preset-key",
        })
        name = saved["api_key_env"]
        with self.assertRaisesRegex(ValueError, "新 API Key"):
            model_config.save_model_config({"provider": "deepseek", "api_key_env": name})
        saved = model_config.save_model_config({"provider": "deepseek"})
        self.assertFalse(saved["configured"])
        self.assertEqual(saved["api_key_env"], "")
        self.assertEqual(json.loads(self.config.read_text())["key_origins"][name], "https://custom.example:443")
        with patch.object(llm_audit, "_read_response") as send:
            with self.assertRaisesRegex(RuntimeError, "API 密钥"):
                llm_audit.request_chat_completion([])
            send.assert_not_called()

    def test_http_routes(self):
        # 使用完整的 HTTP 处理器，兼容不允许监听 TCP 端口的测试沙箱。
        with patch.object(app.ThreadingHTTPServer, "server_bind"), patch.object(
            app.ThreadingHTTPServer, "server_activate",
        ):
            server = app.create_server(
                port=8765, editor=Mock(), runs_dir=self.root, session_store=Mock(), verified_qa_store=Mock(),
            )
        self.addCleanup(server.server_close)

        def call(method, path, payload=None, *, status=200):
            body = json.dumps(payload).encode() if payload is not None else b""
            headers = (
                f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
            )
            client, peer = socket.socketpair()
            with client:
                client.settimeout(5)
                server.process_request(peer, ("127.0.0.1", 0))
                client.sendall(headers.encode("ascii") + body)
                with HTTPResponse(client) as response:
                    response.begin()
                    result = json.loads(response.read())
                    self.assertEqual(response.status, status, result)
                    return result

        self.assertEqual(call("GET", "/api/model-status")["active_profile_id"], "default")
        self.assertIn("ollama", call("GET", "/api/model-presets"))
        result = call("POST", "/api/model-profiles", {"id": "_local", "provider": "ollama", "activate": False})
        self.assertEqual(result["active_profile_id"], "default")
        result = call("POST", "/api/model-config", {"profile_id": "_local", "model": "本机测试模型"})
        self.assertEqual(result["profiles"][1]["model"], "本机测试模型")
        result = call("POST", "/api/model-profiles/switch", {"profile_id": "_local"})
        self.assertEqual(result["model"], "本机测试模型")
        missing = call("POST", "/api/model-profiles/switch", {"profile_id": "missing"}, status=404)
        self.assertEqual(missing["error"], "未找到指定的模型配置方案")
        with patch.object(llm_audit, "request_chat_completion") as request:
            self.assertTrue(call("POST", "/api/model-config/test", {"profile_id": "_local"})["ok"])
            self.assertEqual(request.call_args.kwargs["config"]["model"], "本机测试模型")
        with patch.object(model_config, "discover_ollama_models", return_value={"ok": True}) as discover:
            query = urlencode({"base_url": "http://[::1]:11434/v1"})
            self.assertTrue(call("GET", "/api/model-ollama-models?" + query)["ok"])
            discover.assert_called_once_with("http://[::1]:11434/v1")
        result = call("DELETE", "/api/model-profiles/_local")
        self.assertEqual(result["active_profile_id"], "default")
        result = call("DELETE", "/api/model-profiles/default", status=400)
        self.assertEqual(result["error"], "至少保留一个模型配置方案")


class OllamaTests(IsolatedModelConfigTest):
    MESSAGES = [{"role": "user", "content": "你好"}]
    COMPLETION = b'{"choices":[{"message":{"content":"OK"}}]}'

    def test_remote_ollama_is_rejected_before_any_request(self):
        config = {"provider": "ollama", "base_url": "https://localhost.example:11434/v1",
                  "api_key_env": "OLLAMA_TOKEN", "api_key": "sample-remote-token"}
        message = "本机 Ollama 服务仅允许回环地址（127.0.0.1 / localhost），如需访问远程接口请改选自定义服务商"
        self.assertFalse(model_config.is_api_key_optional(config["provider"], config["base_url"]))
        with patch.object(llm_audit, "_read_response") as send:
            for save in (model_config.save_model_profile, model_config.save_model_config):
                with self.assertRaises(ValueError) as error:
                    save(config)
                self.assertEqual(str(error.exception), message)
            self.assertEqual(model_config.test_model_connection(config), {"ok": False, "message": message})
            with self.assertRaises(RuntimeError) as error:
                llm_audit.request_chat_completion(self.MESSAGES, config=config)
            self.assertEqual(str(error.exception), message)
            send.assert_not_called()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.dotenv.exists())

    def test_loopback_ollama_does_not_follow_redirects(self):
        def redirect(request):
            headers = Message()
            headers["Location"] = "http://192.0.2.1/v1/chat/completions"
            response = addinfourl(BytesIO(), headers, request.full_url, 303)
            response.msg = "See Other"
            return response

        with patch.object(HTTPHandler, "http_open", side_effect=redirect) as send:
            with self.assertRaisesRegex(RuntimeError, "HTTP 303"):
                llm_audit.request_chat_completion(self.MESSAGES, config={"provider": "ollama"})
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].host, "127.0.0.1:11434")

    def test_ollama_without_key_and_with_explicit_key(self):
        with patch.object(llm_audit, "_read_response", return_value=self.COMPLETION) as send:
            result = model_config.test_model_connection({"provider": "ollama"})
            self.assertTrue(result["ok"])
            request = send.call_args.args[0]
            self.assertIsNone(request.get_header("Authorization"))
            body = json.loads(request.data)
            self.assertEqual(body["reasoning_effort"], "none")
            self.assertEqual(body["max_tokens"], 32)
            self.assertNotIn("thinking", body)

            result = model_config.test_model_connection({
                "provider": "ollama", "thinking_mode": "enabled", "api_key": "sample-explicit-token",
            })
            self.assertTrue(result["ok"])
            request = send.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer sample-explicit-token")
            self.assertNotIn("reasoning_effort", json.loads(request.data))
            self.assertNotIn("thinking", json.loads(request.data))

    def test_loopback_port_detection_and_retry_only_for_unsupported_parameter(self):
        config = {"provider": "custom", "base_url": "http://[::1]:11434/v1", "model": "local", "api_key_env": ""}
        for status in (400, 422):
            error = HTTPError("http://[::1]:11434", status, "", {},
                              BytesIO(b'{"error":"Unsupported field reasoning_effort"}'))
            with self.subTest(status=status), patch.object(
                llm_audit, "_read_response", side_effect=[error, self.COMPLETION],
            ) as send:
                self.assertEqual(llm_audit.request_chat_completion(self.MESSAGES, config=config)["content"], "OK")
                first, second = [json.loads(call.args[0].data) for call in send.call_args_list]
                self.assertEqual(first["reasoning_effort"], "none")
                self.assertNotIn("reasoning_effort", second)
                self.assertNotIn("thinking", second)

        error = HTTPError("http://[::1]:11434", 400, "", {}, BytesIO(b'{"error":"invalid model"}'))
        with patch.object(llm_audit, "_read_response", side_effect=error) as send:
            with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
                llm_audit.request_chat_completion(self.MESSAGES, config=config)
            send.assert_called_once()
        with patch.object(llm_audit, "_read_response", return_value=self.COMPLETION) as send:
            config["base_url"] = "http://localhost:8000/v1"
            llm_audit.request_chat_completion(self.MESSAGES, config=config)
            self.assertEqual(json.loads(send.call_args.args[0].data)["thinking"], {"type": "disabled"})
            self.assertIsNone(send.call_args.args[0].get_header("Authorization"))
            config["base_url"] = "https://model.example/v1"
            with self.assertRaisesRegex(RuntimeError, "API 密钥"):
                llm_audit.request_chat_completion(self.MESSAGES, config=config)
            self.assertEqual(send.call_count, 1)

    def test_discovery_uses_local_origin_only_and_never_follows_redirects(self):
        with patch.object(model_config, "HTTPConnection") as connect, patch.object(
            model_config, "HTTPSConnection",
        ) as connect_tls:
            for url in (
                "http://192.0.2.1:11434", "https://localhost.example", "http://localhost@192.0.2.1",
                "http://127.0.0.2", "http://[::ffff:127.0.0.1]", "file:///tmp", "http://[::1]:bad", "",
            ):
                with self.subTest(url=url):
                    self.assertFalse(model_config.discover_ollama_models(url)["ok"])
            connect.assert_not_called()
            connect_tls.assert_not_called()

            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"models":[{"name":"first"},{"name":"second"},{}]}'
            result = model_config.discover_ollama_models("http://[::1]:11434/v1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["base_url"], "http://[::1]:11434/v1")
            self.assertEqual(result["models"], ["first", "second"])
            connect.assert_called_once_with("::1", 11434, timeout=2)
            connect.return_value.request.assert_called_once_with("GET", "/api/tags")

            response.status = 302
            response.getheader.return_value = "http://192.0.2.1/api/tags"
            connect.reset_mock()
            self.assertFalse(model_config.discover_ollama_models()["ok"])
            connect.assert_called_once_with("127.0.0.1", 11434, timeout=2)

            response.status = 200
            response.read.return_value = b'{"models":{}}'
            self.assertFalse(model_config.discover_ollama_models()["ok"])
            connect.return_value.request.side_effect = TimeoutError
            self.assertFalse(model_config.discover_ollama_models()["ok"])


if __name__ == "__main__":
    unittest.main()
