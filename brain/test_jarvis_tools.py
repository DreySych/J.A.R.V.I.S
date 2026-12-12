import json
import os
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import jarvis_tools as jt
import tools_registry


class RegistryTests(unittest.TestCase):
    """Проверяет реестр и вызовы агента без подключения к устройствам и школе."""

    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "registry.json"
        self.module = {
            "module_id": "test-01", "description": "Тестовый модуль.",
            "endpoint": "https://module.invalid", "tools": [],
        }

    def load(self, *tools: dict) -> list[dict]:
        """Загружает временный реестр через обычную точку входа."""
        self.module["tools"] = list(tools)
        self.path.write_text(json.dumps([self.module]), encoding="utf-8")
        return tools_registry.load_tools_from_registry(self.path)

    @staticmethod
    def tool(name: str, method: str, path: str, **params: str) -> dict:
        """Описывает тестовый маршрут в формате JSON-реестра."""
        return {"name": name, "method": method, "path": path, "description": "Действие.", "parameters": params}

    def test_records_and_model_schema(self) -> None:
        source = self.tool("read", "GET", "/read", page="integer", filter="string")
        source.update(optional=["filter"], binary=False, timeout=5)
        records = self.load(source, source)
        expected = dict(source, module_id="test-01", endpoint=self.module["endpoint"],
                        description="Тестовый модуль. Действие.")
        self.assertEqual(records, [expected])
        other = dict(expected, module_id="test_01")
        schemas, index = jt.build_tools([expected, other])
        self.assertEqual([*index.values()], [expected, other])
        self.assertEqual(schemas[0]["name"], "test_01_read")
        self.assertEqual(schemas[0]["parameters"]["required"], ["page"])
        self.assertEqual(schemas[0]["parameters"]["properties"]["page"], {"type": "integer"})
        self.assertNotIn("endpoint", schemas[0])

    def test_bad_registry_returns_no_partial_results(self) -> None:
        valid = self.tool("first", "GET", "/first")
        cases = [None, "{", "{}", json.dumps([None]), json.dumps([dict(self.module, tools={})])]
        for bad in (None, {}, dict(valid, parameters=[]), dict(valid, optional=[1]),
                    dict(valid, binary=1), dict(valid, ext="../x"), dict(valid, timeout=-1)):
            cases.append(json.dumps([dict(self.module, tools=[valid, bad])]))
        for content in cases:
            with self.subTest(content=content), self.assertLogs(tools_registry.logger, level="ERROR"):
                if content is not None:
                    self.path.write_text(content, encoding="utf-8")
                self.assertEqual(jt.load_tools_from_registry(self.path), [])

    @patch("jarvis_tools.requests.request")
    def test_school_flow(self, request: Mock) -> None:
        records = self.load(
            self.tool("sign_in", "POST", "/api/auth/login", login="string", password="string"),
            self.tool("active", "GET", "/api/consultations/schedules/active"),
            self.tool("by_date", "GET", "/api/consultations/schedule", date="string"),
            self.tool("reserve", "POST", "/api/consultations/{scheduleId}/book",
                      scheduleId="string", slotId="integer", shortTitle="string"),
            self.tool("cancel", "DELETE", "/api/consultations/bookings/{bookingId}", bookingId="integer"),
            self.tool("list", "GET", "/api/consultations/schedules"),
        )
        schemas, index = jt.build_tools(records)
        self.assertEqual(len(index), 6)
        self.assertEqual(schemas[0]["parameters"]["properties"], {})
        endpoint = self.module["endpoint"]
        login, password, token = (uuid4().hex for _ in range(3))
        env = {"JARVIS_SCHOOL_ENDPOINT": endpoint, "JARVIS_SCHOOL_LOGIN": login, "JARVIS_SCHOOL_PASSWORD": password}
        tokens = {}
        response = request.return_value
        response.status_code = 200
        response.headers = {"Content-Type": "application/json"}
        response.json.return_value = {"accessToken": token, "refreshToken": uuid4().hex}
        with patch.dict(os.environ, env):
            self.assertEqual(jt.execute_tool_call("test_01_sign_in", {}, index, tokens), "Вход выполнен.")
        request.assert_called_once_with("POST", endpoint + "/api/auth/login", timeout=15,
                                        json={"login": login, "password": password}, headers={}, allow_redirects=False)
        response.json.return_value = {"id": 1}
        response.text = '{"id": 1}'
        calls = [
            ("active", {}, "GET", "/api/consultations/schedules/active", {"params": {}}),
            ("by_date", {"date": "2026-12-15"}, "GET", "/api/consultations/schedule", {"params": {"date": "2026-12-15"}}),
            ("reserve", {"scheduleId": "a/b", "slotId": "5", "shortTitle": "Тема"}, "POST",
             "/api/consultations/a%2Fb/book", {"json": {"slotId": 5, "shortTitle": "Тема"}}),
            ("cancel", {"bookingId": 7}, "DELETE", "/api/consultations/bookings/7", {}),
            ("list", {}, "GET", "/api/consultations/schedules", {"params": {}}),
        ]
        for name, args, method, path, payload in calls:
            with self.subTest(name=name):
                result = jt.execute_tool_call("test_01_" + name, args, index, tokens)
                self.assertEqual(json.loads(result), {"id": 1})
                request.assert_called_with(method, endpoint + path, timeout=15, **payload,
                                           headers={"Authorization": "Bearer " + token}, allow_redirects=False)
        request.reset_mock()
        with patch.dict(os.environ, {"JARVIS_SCHOOL_ENDPOINT": "https://different.invalid"}):
            self.assertTrue(jt.execute_tool_call("test_01_sign_in", {}, index, {}).startswith("Ошибка"))
        request.assert_not_called()

    @patch("jarvis_tools.requests.request")
    def test_binary_and_safe_errors(self, request: Mock) -> None:
        records = self.load(dict(self.tool("download", "GET", "/file"), binary=True, ext="mp4", timeout=60))
        _, index = jt.build_tools(records)
        response = request.return_value
        response.status_code = 200
        response.headers = {"Content-Type": "image/jpeg"}
        response.content = b"\xff\x00"
        with patch.object(jt, "MEDIA_DIR", self.path.parent):
            message = jt.execute_tool_call("test_01_download", {}, index)
        target, = self.path.parent.rglob("*.mp4")
        self.assertIn(str(target), message)
        self.assertEqual(target.read_bytes(), response.content)
        response.json.assert_not_called()
        request.assert_called_once_with("GET", "https://module.invalid/file", params={}, timeout=60)

        response.status_code = 409
        response.text = "https://private.invalid/" + uuid4().hex
        result = jt.execute_tool_call("test_01_download", {}, index)
        self.assertTrue(result.startswith("Ошибка"))
        self.assertNotIn("https://", result)
        self.assertNotIn(response.text, result)

    @patch("openai.OpenAI")
    @patch("memory.MemoryManager")
    def test_agent_exposes_and_dispatches_registry_tools(self, memory: Mock, client: Mock) -> None:
        records = self.load(self.tool("probe", "GET", "/probe"))
        call = SimpleNamespace(type="function_call", name="test_01_probe", call_id="c", arguments="{}",
                               model_dump=lambda **kw: {"type": "function_call", "call_id": "c"})
        create = client.return_value.responses.create
        create.side_effect = [SimpleNamespace(output=[call], output_text=""),
                              SimpleNamespace(output=[], output_text="Готово.")]
        with patch.dict(os.environ, {"YANDEX_FOLDER_ID": "test", "YANDEX_AI_TOKEN": uuid4().hex}), \
             patch.object(jt, "load_tools_from_registry", return_value=records), \
             patch.object(jt.requests, "request") as request:
            response = request.return_value
            response.status_code = 200
            response.headers = {}
            response.text = "результат"
            response.json.side_effect = ValueError()
            agent = runpy.run_path(str(Path(jt.__file__).with_name("jarvis_agent.py")))
            secret = uuid4().hex
            with self.assertLogs(level="INFO") as logs:
                self.assertEqual(agent["ask_jarvis"]("Проверка, пароль=" + secret), "Готово.")
            trace = "\n".join(logs.output)
            for expected in ("Проверка", "Yandex AI Studio", "test_01_probe", "GET /probe"):
                self.assertIn(expected, trace)
            self.assertNotIn(secret, trace)
        first = create.call_args_list[0].kwargs
        self.assertEqual({t.get("name", t["type"]) for t in first["tools"]},
                         {"remember_fact", "web_search", "test_01_probe", "get_active_consultation_schedule",
                          "get_free_consultation_slots", "book_consultation_slot", "cancel_my_consultation_booking",
                          "get_my_consultation_booking", "get_consultation_schedule_by_date"})
        self.assertEqual(create.call_args.kwargs["input"][-1],
                         {"type": "function_call_output", "call_id": "c", "output": "результат"})
        request.assert_called_once_with("GET", "https://module.invalid/probe", timeout=15, params={})
