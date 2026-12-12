"""Школьные консультации: инструменты агента и клиент авторизованного API."""
from __future__ import annotations

import json
import logging
import os
import re
from contextvars import ContextVar
from datetime import date
from threading import Lock

import requests


def _schema(name: str, description: str, fields: dict, required: tuple = ()) -> dict:
    """Описывает доступные модели аргументы функции."""
    return {"type": "function", "name": name, "description": description,
            "parameters": {"type": "object", "properties": fields,
                           "required": list(required), "additionalProperties": False}}


CONSULTATION_TOOLS = (
    _schema("get_active_consultation_schedule", "Покажи учителей и занятость ближайшего расписания консультаций. "
            "Номера слотов называй только для уточнения выбора.", {}),
    _schema("get_free_consultation_slots", "Какие есть свободные консультации? Покажи учителей и свободное время. "
            "Номера слотов называй только для уточнения выбора.", {}),
    _schema("book_consultation_slot",
            "По просьбе записаться ищет свободный слот и бронирует единственное совпадение. "
            "Передай фамилию в именительном падеже или логин и время из запроса. "
            "Передавай slot_id только если пользователь сам выбрал конкретный слот. "
            "При нескольких вариантах спроси пользователя и дождись ответа. Повторная попытка записи "
            "возможна только по явной просьбе пользователя.", {
                "slot_id": {"type": "integer"}, "teacher": {"type": "string"},
                "time": {"type": "string", "description": "Время в формате ЧЧ:ММ"},
                "topic": {"type": "string"},
            }),
    _schema("cancel_my_consultation_booking", "По просьбе об отмене отмени собственную запись на консультацию.", {}),
    _schema("get_my_consultation_booking", "На что я записан? Покажи собственную бронь консультации.", {}),
    _schema("get_consultation_schedule_by_date", "Покажи расписание консультаций на указанную дату. "
            "Номера слотов называй только для уточнения выбора.",
            {"date": {"type": "string", "description": "Дата YYYY-MM-DD"}}, ("date",)),
)
_FIELDS = {tool["name"]: tool["parameters"]["properties"] for tool in CONSULTATION_TOOLS}
CONSULTATION_NAMES = frozenset(_FIELDS)
_ACTIVE = "/api/consultations/schedules/active"
_BY_DATE = "/api/consultations/schedule"
_AUTH_ERROR = "Не удалось войти в систему школы. Проверь настройки доступа"
logger = logging.getLogger(__name__)
_school_request = ContextVar("school_request", default=False)
# В режиме JARVIS_DEBUG urllib3 пишет в этот лог адрес и статус каждого запроса.
logging.getLogger("urllib3.connectionpool").addFilter(lambda record: not _school_request.get())


class SchoolError(Exception):
    """Сообщение школьного сервиса, которое можно показать пользователю."""


class SchoolClient:
    """Хранит токен в памяти и выполняет запросы от имени настроенной учётной записи."""

    def __init__(self) -> None:
        self.base = os.getenv("SCHOOLS_API_BASE_URL", "").rstrip("/")
        self.login = os.getenv("SCHOOLS_API_LOGIN", "")
        self.password = os.getenv("SCHOOLS_API_PASSWORD", "")
        self.token = ""
        self.lock = Lock()

    def _login(self) -> None:
        """Получает новый access token."""
        self.token = ""
        logger.info("Школа → POST, вход в систему")
        response = requests.request("POST", self.base + "/api/auth/login", timeout=15,
                                    allow_redirects=False, json={"login": self.login, "password": self.password})
        if response.status_code != 200:
            logger.warning("Школа: %s", "сбой сервера при входе" if response.status_code >= 500
                           else "сервер отклонил запрос входа")
            raise SchoolError(_AUTH_ERROR)
        try:
            payload = response.json()
        except ValueError:
            logger.warning("Школа: ответ входа содержит некорректный JSON")
            raise SchoolError(_AUTH_ERROR) from None
        token = payload.get("accessToken") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            logger.warning("Школа: в ответе входа отсутствует токен доступа")
            raise SchoolError(_AUTH_ERROR)
        self.token = token

    def request(self, method: str, path: str, **kwargs) -> dict:
        """Повторяет авторизацию один раз при истечении токена."""
        if not self.token:
            self._login()
        for attempt in range(2):
            logger.info("Школа → %s %s, попытка %d", method, path, attempt + 1)
            response = requests.request(method, self.base + path, timeout=15, allow_redirects=False,
                                        headers={"Authorization": "Bearer " + self.token}, **kwargs)
            status = response.status_code
            if status != 401:
                break
            self.token = ""
            if attempt:
                raise SchoolError(_AUTH_ERROR)
            logger.info("Школа отклонила авторизацию, повторяем вход")
            self._login()
        if 200 <= status < 300:
            return response.json() if method == "GET" else {}
        if status == 404:
            raise SchoolError({_ACTIVE: "Сейчас нет активного расписания консультаций",
                               _BY_DATE: "На эту дату расписания нет"}.get(path, "Запись или слот уже недоступны"))
        if status == 409 and method == "POST":
            try:
                archived = response.json().get("message") == "Booking in archived schedule is not allowed"
            except (ValueError, AttributeError):
                archived = False
            raise SchoolError("Запись в это расписание закрыта" if archived else "Этот слот уже занят")
        if status == 400:
            raise SchoolError("Проверь данные запроса на консультацию")
        raise SchoolError("Сервис консультаций сейчас недоступен")

    def run(self, name: str, args: dict) -> str:
        """Выполняет выбранную операцию и возвращает только данные консультации."""
        if not all((self.base, self.login, self.password)):
            missing = [key for key, value in (("SCHOOLS_API_BASE_URL", self.base),
                       ("SCHOOLS_API_LOGIN", self.login), ("SCHOOLS_API_PASSWORD", self.password)) if not value]
            logger.warning("Школа, %s: не заданы %s", name, ", ".join(missing))
            return "Не настроены данные для входа в систему школы"
        try:
            if not isinstance(args, dict) or args.keys() - _FIELDS[name].keys():
                raise SchoolError("Проверь параметры консультации")
            for key, value in args.items():
                expected = int if key == "slot_id" else str
                if type(value) is not expected:
                    raise SchoolError("Проверь параметры консультации")
            with self.lock:
                context = _school_request.set(True)
                try:
                    result = self._run(name, args)
                finally:
                    _school_request.reset(context)
                for secret in (self.token, self.password, self.login):
                    if secret:
                        result = result.replace(secret, "…")
                return re.sub(r"https?://\S+", "…", result, flags=re.I)
        except SchoolError as exc:
            logger.warning("Школа, %s: %s", name, exc)
            return str(exc)
        except requests.RequestException as exc:
            logger.warning("Школа, %s: ошибка запроса (%s)", name, type(exc).__name__)
            return "Не удалось связаться с сервером школы"
        except KeyError as exc:
            logger.warning("Школа, %s: отсутствует ключ %s", name, exc.args[0])
            return "Не удалось прочитать данные консультации"
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning("Школа, %s: неожиданный формат данных (%s)", name, type(exc).__name__)
            return "Не удалось прочитать данные консультации"

    def _run(self, name: str, args: dict) -> str:
        """Читает расписание и проверяет состояние слота перед изменением брони."""
        if name == "get_consultation_schedule_by_date":
            day = args.get("date", "")
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError
            except ValueError:
                raise SchoolError("Укажи дату в формате YYYY-MM-DD") from None
            schedule = self.request("GET", _BY_DATE, params={"date": day})
        else:
            schedule = self.request("GET", _ACTIVE)
        teachers = {t["login"]: t for t in schedule["teachers"]}
        slots = schedule["slots"]
        day = schedule["date"]

        def display(slot: dict, fallback: str = "Учитель") -> str:
            """Возвращает ФИО учителя или указанную замену."""
            t = teachers.get(slot["teacherLogin"], {})
            return " ".join(t[k] for k in ("lastName", "firstName", "patronymic") if t.get(k)) or fallback

        def summary(slot: dict) -> dict:
            """Готовит сведения о слоте для модели."""
            return {"учитель": display(slot), "дата": day, "время": slot["startTime"],
                    "slotId": slot["id"], "свободен": slot.get("booking") is None}

        if name == "get_free_consultation_slots":
            free = [
                {"slotId": s["id"], "startTime": s["startTime"], "teacher": display(s, s["teacherLogin"])}
                for s in slots if s.get("booking") is None
            ]
            return json.dumps({"scheduleId": schedule["id"], "date": day, "slots": free}, ensure_ascii=False)
        mine = next((s for s in slots if (s.get("booking") or {}).get("isMine") is True), None)
        if name in ("get_active_consultation_schedule", "get_consultation_schedule_by_date"):
            return json.dumps({"дата": day, "учителя": [display({"teacherLogin": key}) for key in teachers],
                               "слоты": [summary(s) for s in slots]}, ensure_ascii=False)
        if name == "get_my_consultation_booking":
            if mine is None:
                return "У тебя нет активной брони"
            return (f"Ты записан на консультацию с {display(mine)} на {day} в {mine['startTime']}. "
                    f"Тема: {mine.get('booking')['shortTitle']}")
        if name == "cancel_my_consultation_booking":
            if mine is None:
                return "У тебя нет активной брони на это расписание"
            booking_id = int(mine.get("booking")["id"])
            self.request("DELETE", f"/api/consultations/bookings/{booking_id}")
            return "Отменил твою бронь на консультацию"

        slot_id = args.get("slot_id")
        teacher = args.get("teacher", "").strip().casefold()
        time = args.get("time", "").strip()
        if slot_id is None and not (teacher or time):
            return "Уточни учителя, время или номер слота"
        matches = []
        for slot in slots:
            if slot_id is not None and slot["id"] != slot_id:
                continue
            login = slot["teacherLogin"]
            names = (login, teachers.get(login, {}).get("lastName", ""), display(slot))
            if teacher and teacher not in {n.casefold() for n in names}:
                continue
            if time and time != slot["startTime"]:
                continue
            if slot.get("booking") is None:
                matches.append(slot)
            elif slot_id is not None:
                return "Этот слот уже занят"
        if not matches:
            return "Не нашёл свободного слота с такими параметрами"
        if len(matches) > 1:
            return "Уточни, какой слот выбрать: " + json.dumps([summary(s) for s in matches], ensure_ascii=False)
        if mine is not None:
            return "У тебя уже есть бронь на это расписание"
        slot = matches[0]
        schedule_id = int(schedule["id"])
        self.request("POST", f"/api/consultations/{schedule_id}/book",
                     json={"slotId": slot["id"], "shortTitle": args.get("topic", "").strip() or "Консультация"})
        return f"Забронировал консультацию с {display(slot)} на {day} в {slot['startTime']}"
