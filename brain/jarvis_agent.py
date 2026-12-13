from __future__ import annotations

import os
import sys
import json
import logging
import re
from time import perf_counter
from typing import Callable

import openai
from dotenv import load_dotenv
from consultations_tools import CONSULTATION_NAMES, CONSULTATION_TOOLS, SchoolClient

from jarvis_tools import AUTH_REQUIRED, build_tools, execute_tool_call, load_tools_from_registry
from memory import MemoryManager
from memory_tool import MEMORY_TOOL, make_remember_fact
from prompt import build_instructions

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

load_dotenv()
_school = SchoolClient()

YANDEX_CLOUD_FOLDER = os.getenv("YANDEX_FOLDER_ID")
YANDEX_CLOUD_API_KEY = os.getenv("YANDEX_AI_TOKEN")
YANDEX_CLOUD_MODEL = "deepseek-v4.1-flash"

if not YANDEX_CLOUD_FOLDER:
    raise RuntimeError("В .env не задан YANDEX_FOLDER_ID")

if not YANDEX_CLOUD_API_KEY:
    raise RuntimeError("В .env не задан YANDEX_AI_TOKEN")

client = openai.OpenAI(
    api_key=YANDEX_CLOUD_API_KEY,
    base_url="https://ai.api.cloud.yandex.net/v1",
    project=YANDEX_CLOUD_FOLDER,
    timeout=60.0,
)

_memory = MemoryManager()
_remember_fact = make_remember_fact(_memory)

MEMORY_TOOL_NAME = "remember_fact"
MAX_MEMORY_CALLS = 3
MAX_TOOL_CALLS = 5
logger = logging.getLogger(__name__)


def _log_question(text: str) -> str:
    """Готовит текст вопроса для однострочной записи в журнале."""
    for key in ("SCHOOLS_API_LOGIN", "SCHOOLS_API_PASSWORD", "YANDEX_AI_TOKEN",
                "JARVIS_SCHOOL_LOGIN", "JARVIS_SCHOOL_PASSWORD"):
        value = os.getenv(key)
        if value:
            text = text.replace(value, "[скрыто]")
    text = re.sub(r"https?://\S+", "[адрес]", text, flags=re.I)
    text = re.sub(r"""\b(?:bearer|логин|пароль|токен|login|password|(?:(?:access|refresh)[_ -]?)?token)\b["']?(?:\s*[:=]\s*|\s+).*$""",
                  "[данные скрыты]", " ".join(text.split()), flags=re.I)
    return text

def to_api_items(messages):
    items = []
    for m in messages:
        if m.get("type") == "tool":
            items.append({
                "role": "assistant",
                "content": f"[{m.get('name')}] {m.get('content')}",
            })
        elif m.get("role") in ("user", "assistant") and m.get("content"):
            items.append({"role": m["role"], "content": m["content"]})
    return items

def _create_model_response(on_text: Callable[[str], None] | None = None, **kwargs):
    if on_text is None:
        return client.responses.create(**kwargs)

    with client.responses.create(stream=True, **kwargs) as stream:
        for event in stream:
            if event.type == "response.output_text.delta":
                on_text(event.delta)
            elif event.type in ("response.completed", "response.incomplete"):
                return event.response
            elif event.type in ("response.failed", "error"):
                raise RuntimeError(f"Поток модели завершился событием {event.type}")
    raise RuntimeError("Поток модели завершился без результата")


def ask_jarvis(user_text: str, *, on_text: Callable[[str], None] | None = None) -> str:
    """Обрабатывает запрос с текущим реестром модулей и встроенными инструментами."""

    if not user_text or not user_text.strip():
        return "Сэр, сформулируйте запрос, пожалуйста."

    tools = load_tools_from_registry()
    all_tools, tool_registry = build_tools(tools, builtins=(
        {"type": "web_search", "search_context_size": "low"},
        MEMORY_TOOL,
        *CONSULTATION_TOOLS,
    ))
    access_tokens = {}

    turn = _memory.add_user(user_text.strip())
    logger.info("Запрос %s, вопрос для JARVIS: %s", turn, _log_question(user_text))
    conversation = to_api_items(_memory.get_history())

    max_iterations = 5
    output_text = ""
    tool_calls_done = 0
    memory_calls = 0
    executed_signatures = set()

    for iteration in range(max_iterations):
        is_last = iteration == max_iterations - 1
        logger.info("Запрос %s → Yandex AI Studio /responses, модель %s, шаг %d",
                    turn, YANDEX_CLOUD_MODEL, iteration + 1)
        model_started = perf_counter()
        first_text = True

        def publish(delta: str) -> None:
            nonlocal first_text
            if first_text and delta.strip():
                logger.info("Запрос %s: первый текст модели на шаге %d за %.3f с",
                            turn, iteration + 1, perf_counter() - model_started)
                first_text = False
            on_text(delta)

        try:
            response = _create_model_response(
                publish if on_text is not None else None,
                model=f"gpt://{YANDEX_CLOUD_FOLDER}/{YANDEX_CLOUD_MODEL}",
                temperature=0.4,
                instructions=build_instructions(_memory),
                input=conversation,
                max_output_tokens=1500,
                tools=None if is_last else all_tools,
            )
        except Exception as e:
            _memory.add_assistant("Сэр, произошла ошибка при обращении к модели.", turn)
            logger.error("Запрос %s: сбой Yandex AI Studio (%s), статус %s",
                         turn, type(e).__name__, getattr(e, "status_code", None) or "не получен")
            raise
        logger.info("Запрос %s: шаг модели %d занял %.3f с",
                    turn, iteration + 1, perf_counter() - model_started)

        output_text = getattr(response, "output_text", "")

        if hasattr(response, "output") and response.output:
            if any(getattr(item, "type", None) == "web_search_call" for item in response.output):
                logger.info("Запрос %s: модель вызвала веб-поиск", turn)
            calls = [
                item for item in (getattr(response, "output", None) or [])
                if getattr(item, "type", None) == "function_call"
            ]

            if calls:
                if output_text:
                    conversation.append({"role": "assistant", "content": output_text})

                for item in calls:
                    tool_started = perf_counter()
                    call_id = getattr(item, "call_id", "")
                    name = getattr(item, "name", "")
                    arguments_str = getattr(item, "arguments", "")
                    logger.info("Запрос %s → инструмент %s", turn, name)

                    try:
                        arguments_dict = json.loads(arguments_str or "{}")
                    except (json.JSONDecodeError, TypeError):
                        logger.warning("Запрос %s: модель передала некорректный JSON для %s", turn, name)
                        arguments_dict = {}

                    # Новый выбор для бронирования требует следующего сообщения пользователя.
                    signature = (name, "" if name == "book_consultation_slot" else arguments_str)

                    if name == MEMORY_TOOL_NAME:
                        if memory_calls >= MAX_MEMORY_CALLS:
                            result = "Отклонено: слишком много фактов за один ответ."
                        else:
                            memory_calls += 1
                            try:
                                result = _remember_fact(**arguments_dict)
                            except TypeError as exc:
                                result = "Ошибка вызова remember_fact: {0}".format(exc)
                    elif signature in executed_signatures:
                        result = "Отклонено: этот вызов уже выполнялся в текущем запросе."
                    elif tool_calls_done >= MAX_TOOL_CALLS:
                        result = "Отклонено: слишком много вызовов инструментов за один ответ."
                    else:
                        executed_signatures.add(signature)
                        try:
                            if name in CONSULTATION_NAMES:
                                result = _school.run(name, arguments_dict)
                            else:
                                result = execute_tool_call(name, arguments_dict, tool_registry, access_tokens)
                        except Exception as exc:
                            logging.error("Сбой инструмента %s (%s)", name, type(exc).__name__)
                            result = "Ошибка: не удалось выполнить операцию."
                        if result == AUTH_REQUIRED:
                            executed_signatures.discard(signature)
                        tool_calls_done += 1 if not result.startswith("Ошибка") else 0

                    result = str(result)
                    logger.info("Запрос %s: инструмент %s занял %.3f с",
                                turn, name, perf_counter() - tool_started)
                    if name in tool_registry and result.startswith(("Ошибка", "Отклонено")):
                        logger.warning("Запрос %s, инструмент %s: вызов завершился ошибкой или был отклонён", turn, name)

                    if not result.startswith("Отклонено"):
                        _memory.add_tool(name, result, turn)

                    conversation.append(item.model_dump(exclude_none=True))
                    conversation.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": result,
                    })

                continue

        if not output_text:
            logger.warning("Запрос %s: модель не вернула текст ответа на шаге %d", turn, iteration + 1)
            fallback = "Сэр, мне не удалось сформировать ответ. Попробуйте повторить запрос."
            _memory.add_assistant(fallback, turn)
            return fallback

        logger.info("Запрос %s: модель вернула ответ на шаге %d", turn, iteration + 1)

        _memory.add_assistant(output_text, turn)

        return output_text

    if output_text:
        _memory.add_assistant(output_text, turn)
        return output_text

    fallback = "Сэр, не удалось завершить обработку запроса."
    _memory.add_assistant(fallback, turn)
    return fallback

if __name__ == "__main__":
    user_text = ("Узнай официальный курс доллара США к российскому рублю на сегодня по данным Банка России. "
                 "Назови курс, дату его действия и укажи, что это официальный курс ЦБ.")
    print(ask_jarvis(user_text))
