"""Проверка школьных инструментов с имитацией HTTP-ответов."""
import json
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import requests

from consultations_tools import CONSULTATION_NAMES, SchoolClient


class ConsultationTests(unittest.TestCase):
    def setUp(self) -> None:
        env = {"SCHOOLS_API_BASE_URL": "https://school.invalid",
               "SCHOOLS_API_LOGIN": uuid4().hex, "SCHOOLS_API_PASSWORD": uuid4().hex}
        with patch.dict(os.environ, env):
            self.school = SchoolClient()
        http = patch("consultations_tools.requests.request")
        self.http = http.start()
        self.addCleanup(http.stop)
        self.token = uuid4().hex
        self.auth = self.response(200, {"accessToken": self.token, "refreshToken": uuid4().hex})
        self.schedule = {
            "id": 7, "date": "2026-12-15",
            "teachers": [{"login": "teacher-a", "lastName": "Иванов", "firstName": "Иван"}],
            "slots": [{"id": 101, "teacherLogin": "teacher-a", "startTime": "14:00"},
                      {"id": 102, "teacherLogin": "teacher-a", "startTime": "15:00",
                       "booking": {"id": 42, "isMine": False, "userLogin": "private-user"}}],
        }
        self.active = self.response(200, self.schedule)

    @staticmethod
    def response(status: int, data: dict) -> Mock:
        """Создаёт HTTP-ответ с заданным статусом и телом."""
        return Mock(status_code=status, json=Mock(return_value=data))

    def test_schedule_free_date_and_token_reuse(self) -> None:
        self.http.side_effect = [self.auth, self.active, self.active, self.active]
        result = self.school.run("get_active_consultation_schedule", {})
        self.assertNotIn("private-user", result)
        self.assertNotIn("teacher-a", result)
        self.assertEqual([s["свободен"] for s in json.loads(result)["слоты"]], [True, False])
        slots = json.loads(self.school.run("get_free_consultation_slots", {}))["slots"]
        self.assertEqual([s["slotId"] for s in slots], [101])
        self.assertEqual(result, self.school.run("get_consultation_schedule_by_date", {"date": "2026-12-15"}))
        last = self.http.call_args
        self.assertTrue(last.args[1].endswith("/api/consultations/schedule"))
        self.assertEqual(last.kwargs["params"], {"date": "2026-12-15"})
        self.assertEqual(last.kwargs["headers"], {"Authorization": "Bearer " + self.token})
        self.assertEqual(self.http.call_count, 4)

    def test_free_slots_from_active_schedule(self) -> None:
        schedule = {
            "id": 19, "date": "2026-12-05", "status": "ACTIVE",
            "teachers": [{"login": "teacher-a", "lastName": "Иванов", "firstName": "Иван", "patronymic": "Иванович"}],
            "slots": [{"id": 883, "teacherLogin": "teacher-a", "startTime": "09:00",
                       "booking": {"id": 640, "userLogin": "private-user", "shortTitle": "Тема",
                                   "bookedByFullName": "Ученик", "isMine": False}},
                      {"id": 884, "teacherLogin": "teacher-a", "startTime": "09:30"}],
        }
        self.school.token = self.token
        self.http.return_value = self.response(200, schedule)
        expected = {"slotId": 884, "startTime": "09:30", "teacher": "Иванов Иван Иванович"}
        for booking in ({}, {"booking": None}):
            with self.subTest(booking=booking):
                schedule["slots"][1].update(booking)
                result = json.loads(self.school.run("get_free_consultation_slots", {}))
                self.assertEqual(result, {"scheduleId": 19, "date": "2026-12-05", "slots": [expected]})
        schedule["teachers"].clear()
        result = json.loads(self.school.run("get_free_consultation_slots", {}))
        self.assertEqual(result["slots"][0]["teacher"], "teacher-a")
        schedule["slots"].pop()
        self.assertEqual(json.loads(self.school.run("get_free_consultation_slots", {}))["slots"], [])

    def test_missing_required_key_is_logged(self) -> None:
        self.schedule["slots"][0].pop("startTime")
        self.http.side_effect = [self.auth, self.active]
        with self.assertLogs("consultations_tools", level="WARNING") as logs:
            result = self.school.run("get_free_consultation_slots", {})
        self.assertEqual(result, "Не удалось прочитать данные консультации")
        self.assertEqual(logs.records[0].getMessage(),
                         "Школа, get_free_consultation_slots: отсутствует ключ startTime")

    def test_book_unique_teacher_time_and_existing_booking(self) -> None:
        self.http.side_effect = [self.auth, self.active, self.response(200, {}), self.active, self.active]
        result = self.school.run("book_consultation_slot", {"teacher": "Иванов", "time": "14:00"})
        self.assertIn("Иванов Иван на 2026-12-15 в 14:00", result)
        last = self.http.call_args
        self.assertEqual(last.args, ("POST", self.school.base + "/api/consultations/7/book"))
        self.assertEqual(last.kwargs["json"], {"slotId": 101, "shortTitle": "Консультация"})
        self.assertEqual(self.school.run("book_consultation_slot", {"slot_id": 102}), "Этот слот уже занят")
        self.schedule["slots"][1]["booking"]["isMine"] = True
        self.assertIn("уже есть бронь", self.school.run("book_consultation_slot", {"slot_id": 101}))
        self.assertEqual(self.http.call_count, 5)

    def test_ambiguous_and_missing_matches_only_read(self) -> None:
        self.schedule["slots"][1]["booking"] = None
        self.http.side_effect = [self.auth, self.active, self.active]
        result = self.school.run("book_consultation_slot", {"teacher": "teacher-a"})
        for expected in ("Уточни", "14:00", "15:00"):
            self.assertIn(expected, result)
        self.assertIn("Не нашёл", self.school.run("book_consultation_slot", {"teacher": "Петров"}))
        self.assertEqual([c.args[0] for c in self.http.call_args_list], ["POST", "GET", "GET"])

    def test_only_own_booking_can_be_read_or_cancelled(self) -> None:
        self.http.side_effect = [self.auth, self.active, self.active, self.active, self.active, self.response(204, {})]
        self.assertEqual(self.school.run("get_my_consultation_booking", {}), "У тебя нет активной брони")
        self.assertIn("нет активной брони", self.school.run("cancel_my_consultation_booking", {}))
        self.schedule["slots"][1]["booking"].update(isMine=True, shortTitle="Математика")
        self.assertIn("Тема: Математика", self.school.run("get_my_consultation_booking", {}))
        self.assertEqual(self.school.run("cancel_my_consultation_booking", {}), "Отменил твою бронь на консультацию")
        self.assertEqual(self.http.call_args.args, ("DELETE", self.school.base + "/api/consultations/bookings/42"))

    def test_reauthorize_once_and_replay_same_request(self) -> None:
        self.http.side_effect = [self.auth, self.active, self.response(401, {}), self.auth, self.response(401, {})]
        result = self.school.run("book_consultation_slot", {"slot_id": 101, "topic": "Алгебра"})
        self.assertEqual(result, "Не удалось войти в систему школы. Проверь настройки доступа")
        first, retry = self.http.call_args_list[2], self.http.call_args_list[4]
        self.assertEqual(first.args, retry.args)
        self.assertEqual(first.kwargs["json"], retry.kwargs["json"])
        self.assertEqual(self.http.call_count, 5)

    def test_missing_configuration_and_invalid_date(self) -> None:
        self.assertIn("YYYY-MM-DD", self.school.run("get_consultation_schedule_by_date", {"date": "2026-02-31"}))
        self.school.password = ""
        for name in CONSULTATION_NAMES:
            self.assertEqual(self.school.run(name, {}), "Не настроены данные для входа в систему школы")
        self.http.assert_not_called()

    def test_safe_errors(self) -> None:
        self.school.token = self.token
        for status, expected in [(400, "Проверь данные запроса на консультацию"),
                                 (404, "Сейчас нет активного расписания консультаций"),
                                 (500, "Сервис консультаций сейчас недоступен")]:
            with self.subTest(status=status):
                self.http.return_value = self.response(status, {"message": self.school.password})
                self.assertEqual(self.school.run("get_active_consultation_schedule", {}), expected)
        self.http.side_effect = [self.active, self.response(409, {}), requests.Timeout(self.school.base)]
        self.assertEqual(self.school.run("book_consultation_slot", {"slot_id": 101}), "Этот слот уже занят")
        with self.assertLogs("consultations_tools", level="INFO") as logs:
            self.assertEqual(self.school.run("get_free_consultation_slots", {}), "Не удалось связаться с сервером школы")
        trace = "\n".join(logs.output)
        self.assertIn("GET /api/consultations/schedules/active", trace)
        self.assertIn("Timeout", trace)
        for secret in (self.school.login, self.school.password, self.token, self.school.base):
            self.assertNotIn(secret, trace)
