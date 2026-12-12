from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
REGISTRY_PATH = Path(__file__).with_name("modules_registry.json")
_PATH_PARAM = re.compile(r"\{([^{}]+)\}")


def _require_text(record: dict, *keys: str) -> None:
    """Проверяет обязательные текстовые поля записи."""
    for key in keys:
        if not isinstance(record.get(key), str) or not record[key].strip():
            raise ValueError(f"поле {key} должно содержать текст")


def _read_tool(module: dict, tool: dict) -> dict:
    """Проверяет описание инструмента и присоединяет данные его модуля."""
    if not isinstance(tool, dict):
        raise ValueError("элемент tools должен быть объектом")
    _require_text(tool, "name", "description", "method", "path")
    params = tool.get("parameters")
    if not isinstance(params, dict) or not all(
        name.strip() and isinstance(kind, str) and kind.strip()
        for name, kind in params.items()
    ):
        raise ValueError("parameters должен содержать имена и типы параметров")
    optional = tool.get("optional", [])
    if not isinstance(optional, list) or not all(isinstance(p, str) and p in params for p in optional):
        raise ValueError("optional должен перечислять имена объявленных параметров")
    path = tool["path"]
    literal = _PATH_PARAM.sub("", path)
    if not path.startswith("/") or "{" in literal or "}" in literal:
        raise ValueError("неверный путь инструмента")
    if not set(_PATH_PARAM.findall(path)) <= (params.keys() - optional):
        raise ValueError("параметры шаблона пути должны быть обязательными")
    if not re.fullmatch(r"[A-Za-z]+", tool["method"]):
        raise ValueError("неверный HTTP-метод")
    for key in ("binary", "query"):
        if key in tool and not isinstance(tool[key], bool):
            raise ValueError(f"поле {key} должно быть логическим")
    if "ext" in tool:
        ext = tool["ext"]
        if not isinstance(ext, str) or not re.fullmatch(r"[a-zA-Z0-9]+", ext):
            raise ValueError("неверное расширение файла")
    if "timeout" in tool:
        timeout = tool["timeout"]
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout должен быть положительным числом")

    fields = ("name", "method", "path", "parameters", "optional", "binary", "ext", "timeout", "query")
    record = {key: tool[key] for key in fields if key in tool}
    description = module["description"].strip()
    separator = " " if description.endswith((".", "!", "?", "…")) else ". "
    record.update(
        module_id=module["module_id"],
        endpoint=module["endpoint"],
        description=description + separator + tool["description"].strip(),
    )
    return record


def load_tools_from_registry(path: str | Path = REGISTRY_PATH) -> list[dict]:
    """Читает все инструменты из JSON. При ошибке записывает её в лог и возвращает пустой список."""
    try:
        with Path(path).open(encoding="utf-8-sig") as source:
            modules = json.load(source)
        if not isinstance(modules, list):
            raise ValueError("ожидался список модулей")
        records = {}
        for module in modules:
            if not isinstance(module, dict) or not isinstance(module.get("tools"), list):
                raise ValueError("каждый модуль должен содержать список tools")
            _require_text(module, "module_id", "description", "endpoint")
            endpoint = urlsplit(module["endpoint"])
            if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
                    or endpoint.username is not None or endpoint.query or endpoint.fragment):
                raise ValueError("неверный endpoint модуля")
            for tool in module["tools"]:
                record = _read_tool(module, tool)
                records.setdefault((record["module_id"], record["name"]), record)
        return list(records.values())
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        logger.error("Не удалось загрузить реестр инструментов %s: %s", path, exc)
        return []
