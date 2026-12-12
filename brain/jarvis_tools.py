from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import requests

if __package__:
    from .tools_registry import REGISTRY_PATH, _PATH_PARAM, load_tools_from_registry
else:
    from tools_registry import REGISTRY_PATH, _PATH_PARAM, load_tools_from_registry

if os.getenv("JARVIS_DEBUG"):
    logging.basicConfig(level=logging.DEBUG)
else:
    logging.basicConfig(level=logging.INFO)
    for name in ("urllib3", "httpcore", "httpcore2", "httpx", "httpx2", "openai"):
        logging.getLogger(name).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)
MEDIA_DIR = Path(__file__).with_name("media")
AUTH_REQUIRED = "Ошибка: требуется повторный вход."
_TYPE_MAP = {
    "int": "integer", "integer": "integer",
    "float": "number", "double": "number", "number": "number",
    "str": "string", "string": "string",
    "bool": "boolean", "boolean": "boolean",
    "object": "object", "array": "array",
}


def _is_login(tool: dict) -> bool:
    """Определяет вход в API школы по маршруту, независимо от имени функции."""
    return tool["method"].upper() == "POST" and tool["path"] == "/api/auth/login"


def build_tools(records: list[dict], builtins: tuple[dict, ...] = ()) -> tuple[list[dict], dict[str, dict]]:
    """Собирает общий список для модели и индекс HTTP-инструментов для исполнения."""
    tools = list(builtins)
    used = {tool.get("name", tool["type"]) for tool in tools}
    registry = {}
    for record in records:
        base = record["module_id"].replace("-", "_") + "_" + record["name"]
        base = re.sub(r"[^a-zA-Z0-9_-]", "_", base)[:64]
        name = base
        number = 1
        while name in used:
            number += 1
            suffix = f"_{number}"
            name = base[:64 - len(suffix)] + suffix
        used.add(name)
        properties = {}
        for key, kind in record["parameters"].items():
            if _is_login(record) and key in ("login", "password"):
                continue
            kind = _TYPE_MAP.get(kind.lower(), "string")
            properties[key] = {"type": kind, "items": {}} if kind == "array" else {"type": kind}
        tools.append({
            "type": "function",
            "name": name,
            "description": record["description"],
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": [key for key in properties if key not in record.get("optional", [])],
                "additionalProperties": False,
            },
        })
        registry[name] = record
    return tools, registry


def _request_params(tool: dict, arguments: dict) -> dict:
    """Проверяет аргументы и приводит их к типам, объявленным в реестре."""
    parameters = tool["parameters"]
    if arguments.keys() - parameters.keys():
        raise ValueError("передан неизвестный параметр.")
    body = {}
    for key, kind in parameters.items():
        value = arguments.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            if key in tool.get("optional", []):
                continue
            raise ValueError(f"укажите обязательный параметр '{key}'.")
        kind = _TYPE_MAP.get(kind.lower(), "string")
        try:
            if kind == "integer":
                value = int(value)
            elif kind == "number":
                value = float(value)
            elif kind == "boolean" and isinstance(value, str):
                value = {"true": True, "1": True, "yes": True,
                         "false": False, "0": False, "no": False}[value.lower()]
        except (ValueError, KeyError, TypeError, OverflowError):
            raise ValueError(f"проверьте значение параметра '{key}'.") from None
        body[key] = value
    return body


def _media_path(directory: Path, name: str, ext: str) -> Path:
    """Выбирает локальное имя файла с расширением из описания инструмента."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).name)
    return directory / (name if name.lower().endswith("." + ext.lower()) else f"{name}.{ext}")


def _save_media(path: Path, data: bytes) -> str:
    """Публикует полностью полученный файл и возвращает его путь для ассистента."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)
    return f"Файл сохранён: {path} ({len(data) / 1024:.0f} КБ)"


def _http_error(status: int) -> str:
    """Переводит статус API в короткое сообщение без содержимого запроса и ответа."""
    messages = {
        400: "проверьте параметры запроса.",
        403: "недостаточно прав для этой операции.",
        404: "запрошенные данные не найдены.",
        409: "операция конфликтует с текущим состоянием данных.",
        429: "слишком много запросов. Попробуйте позже.",
    }
    if status == 401:
        return AUTH_REQUIRED
    return "Ошибка: " + messages.get(status, "модуль не смог выполнить запрос.")


def execute_tool_call(tool_name: str, arguments_dict: dict, tool_registry: dict[str, dict],
                      access_tokens: dict[tuple[str, str], str] | None = None) -> str:
    """Вызывает HTTP-инструмент по его описанию. Токены входа живут в контексте вызовов агента."""
    tool = tool_registry.get(tool_name)
    if tool is None:
        return "Ошибка: инструмент не найден."
    if not isinstance(arguments_dict, dict):
        return "Ошибка: ожидается объект с параметрами инструмента."

    arguments = dict(arguments_dict)
    endpoint = tool["endpoint"].rstrip("/")
    method = tool["method"].upper()
    path = tool["path"]
    module_key = (tool["module_id"], endpoint)
    headers = {}
    credentials = {}
    login = _is_login(tool)
    if login:
        # Реестр пополняется через HTTP. Только настроенный адрес может получить пароль.
        if endpoint != os.getenv("JARVIS_SCHOOL_ENDPOINT", "").rstrip("/"):
            return "Ошибка: для входа нужно настроить адрес школьного сервиса."
        if tool.get("query"):
            return "Ошибка: вход в школьный сервис требует передачи данных в теле запроса."
        credentials = {
            "login": os.getenv("JARVIS_SCHOOL_LOGIN"),
            "password": os.getenv("JARVIS_SCHOOL_PASSWORD"),
        }
        if not all(credentials.values()):
            return "Ошибка: учётные данные школы не настроены."
        for key, value in credentials.items():
            if key in tool["parameters"]:
                arguments[key] = value
    elif access_tokens and module_key in access_tokens and path.startswith("/api/consultations/"):
        headers["Authorization"] = "Bearer " + access_tokens[module_key]

    try:
        body = _request_params(tool, arguments)
    except ValueError as exc:
        return f"Ошибка: {exc}"
    body.update(credentials)
    path_keys = _PATH_PARAM.findall(path)
    path = _PATH_PARAM.sub(lambda match: quote(str(body[match[1]]), safe=""), path)
    for key in set(path_keys):
        del body[key]
    directory = MEDIA_DIR / tool_name
    file_name = str(body.get("name") or tool_name)
    if tool["name"] == "get_media" and tool.get("binary") and "type" in body:
        media_type = str(body.get("type", "")).strip().lower()
        media_type = {"photo": "jpeg", "image": "jpeg", "video": "mp4"}.get(media_type, media_type)
        body["type"] = media_type
        if media_type in ("mp4", "jpeg"):
            ext = tool.get("ext", media_type)
            directory = directory / media_type
            if tool["module_id"] == "camera-01" and ext == media_type:
                # У этой камеры ранее скачанные записи лежат непосредственно в media.
                directory = MEDIA_DIR
            cached = _media_path(directory, file_name, ext)
            if cached.is_file():
                return f"Файл уже сохранён локально: {cached}"

    use_query = tool.get("query") or method == "GET"
    kwargs = {}
    if use_query:
        kwargs["params"] = body
    elif body or method != "DELETE":
        kwargs["json"] = body
    if headers or login:
        kwargs.update(headers=headers, allow_redirects=False)
    try:
        logger.info("Инструмент %s → модуль %s, %s %s", tool_name, tool["module_id"],
                    method, tool["path"].partition("?")[0])
        response = requests.request(method, endpoint + path, timeout=tool.get("timeout", 15), **kwargs)
        if not 200 <= response.status_code < 300:
            logger.warning("Инструмент %s получил статус %d", tool_name, response.status_code)
            if response.status_code == 401 and access_tokens is not None:
                access_tokens.pop(module_key, None)
            return _http_error(response.status_code)
        if login:
            data = response.json()
            token = data.get("accessToken") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token.strip() or access_tokens is None:
                return "Ошибка: не удалось подтвердить вход."
            access_tokens[module_key] = token
            return "Вход выполнен."
        content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if tool.get("binary") or content_type.startswith(("video/", "image/", "audio/", "application/octet-stream")):
            subtype = content_type.partition("/")[2]
            fallback = subtype if re.fullmatch("[a-z0-9]+", subtype) else "bin"
            target = _media_path(directory, file_name, tool.get("ext", fallback))
            return _save_media(target, response.content)
        if not response.text.strip():
            return "Готово, модуль не вернул данных."
        try:
            data = response.json()
        except ValueError:
            if "json" in content_type:
                return "Ошибка: модуль вернул нечитаемый ответ."
            return response.text.strip()
        if isinstance(data, dict) and isinstance(data.get("text"), str):
            return data["text"]
        return json.dumps(data, ensure_ascii=False)
    except requests.Timeout:
        logger.warning("Инструмент %s: превышено время ожидания (%s с)", tool_name, tool.get("timeout", 15))
        return "Ошибка: модуль не ответил вовремя. Команда могла выполниться."
    except requests.RequestException as exc:
        logger.warning("Инструмент %s: ошибка запроса (%s)", tool_name, type(exc).__name__)
        return "Ошибка: не удалось получить ответ от модуля."
    except (OSError, ValueError) as exc:
        logger.warning("Инструмент %s: сбой обработки ответа (%s)", tool_name, type(exc).__name__)
        return "Ошибка: не удалось обработать ответ модуля."


if __name__ == "__main__":
    records = load_tools_from_registry()
    print(f"Загружено инструментов: {len(records)}")
    for record in records:
        print(f"{record['module_id']}: {record['name']}")
