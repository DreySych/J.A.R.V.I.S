# J.A.R.V.I.S.
Just A Really Very Intelligent System

### Самая свежая версия уже в ветке main!
Важно указать личные ключ и папку в env, иначе агент не будет работать

Также запустите файл `download_models.py` для подключения необходимых голосовых моделей
## Что уже сделано

- Настроено взаимодействие с Yandex AI Studio через OpenAI‑совместимый клиент (модель deepseek-v4-flash/latest)
- Реализован базовый агент J.A.R.V.I.S.:
  - файл: `brain/jarvis_agent.py`
  - функция: `ask_jarvis()`
- Подключён веб‑поиск
- Интеграция с Flask:
  - endpoint `POST /api/chat` принимает JSON `{"text": "..."}`
  - вызывает `ask_jarvis(...)` и получает текстовый ответ
  - текст передаётся в Silero TTS (модель для озвучки)
  - результат возвращается как WAV‑файл (`audio/wav`)

## Пробное распознавание GigaAM-v4

Модель `v4_rnnt` распознаёт русские и английские команды на ноутбуке. Голосовой клиент Raspberry Pi использует Vosk для слова активации «Джарвис» и подстраховки при сбое распознавания. Запись после активации передаётся по локальной сети на `POST /api/transcribe`, а распознанный текст идёт в существующий `POST /api/chat`.

На ноутбуке нужен пакет GigaAM из официального репозитория и Python 3.10 или новее. Из корня проекта команда `python -m brain.gigaam_asr` загружает модель в `models/gigaam` и проверяет, что она открывается. Включение выполняется через `JARVIS_ASR=gigaam` в `.env` на ноутбуке и на Raspberry Pi. У клиента `speaker/speaker-rasp.py` адрес `SERVER_URL` должен указывать на ноутбук. Установка GigaAM на Raspberry Pi не требуется. Для возврата к Vosk используйте `JARVIS_ASR=vosk`. [Репозиторий GigaAM](https://github.com/salute-developers/GigaAM)

## Инструменты модулей

При каждом обращении JARVIS читает `brain/modules_registry.json`. Модель видит инструменты модулей вместе с веб-поиском и `remember_fact`. Например, `set_color` модуля `light-01` доступен модели под именем `light_01_set_color`.

Из корня проекта можно вывести количество и названия загруженных инструментов командой `python -m brain.jarvis_tools` или вызвать загрузчик напрямую.

```python
from brain.jarvis_tools import load_tools_from_registry

tools = load_tools_from_registry()
print(len(tools), [tool["name"] for tool in tools])
```

Для проверки загрузки и HTTP-вызовов выполните `python -m unittest discover -s brain -p test_jarvis_tools.py`. Тесты используют временный реестр и имитируют ответы сервисов.

Для школьного модуля укажите в окружении JARVIS адрес сервиса `JARVIS_SCHOOL_ENDPOINT` (тот же `endpoint`, что у модуля), а также `JARVIS_SCHOOL_LOGIN` и `JARVIS_SCHOOL_PASSWORD`. Зарегистрированный инструмент входа использует их при вызове `POST /api/auth/login`. Токен действует в пределах текущего запроса к ассистенту и передаётся при вызовах консультаций того же модуля. Имена параметров пути в JSON должны совпадать с именами в фигурных скобках, например `{scheduleId}`. Параметр `date` для получения расписания передаётся в строке запроса. [Описание API школы](brain/integrations/consultation-booking-flow.md)
