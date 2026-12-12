from flask import Flask, request, jsonify, send_file
from werkzeug.serving import is_running_from_reloader
from pathlib import Path
from time import perf_counter
import os
from voice_load_2 import detect_tts_language, synthesize_wav
from jarvis_agent import ask_jarvis
import json
import traceback
from dotenv import load_dotenv
load_dotenv()

app = Flask(__name__)

AUDIO_DIR = Path(__file__).resolve().parent / "audio"
AUDIO_DIR.mkdir(exist_ok=True)

REGISTRY_PATH = Path(__file__).parent / "modules_registry.json"

RESPONSE_PATH = Path(__file__).parent / "audio" / "response.wav"


@app.route("/api/test", methods=["GET"])
def test_endpoint():
    return jsonify({
        "status": "ok",
        "message": "J.A.R.V.I.S. готов к работе"
    })


@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    user_text = data.get("text", "")

    if not user_text.strip():
        app.logger.warning("POST /api/chat: пустой вопрос")
        return jsonify({
            "success": False,
            "error": "Пустой запрос"
        }), 400

    stage = "обращение к агенту"
    started = perf_counter()
    try:
        response_text = ask_jarvis(user_text)
        agent_finished = perf_counter()
        language = detect_tts_language(response_text)
        stage = "синтез речи"
        synthesis_started = perf_counter()
        synthesize_wav(response_text, RESPONSE_PATH, language=language)
        audio_ready = perf_counter()
        app.logger.info(
            "POST /api/chat [%s]: агент %.2f с, подготовка и синтез %.2f с, WAV готов за %.2f с",
            language, agent_finished - started, audio_ready - synthesis_started,
            audio_ready - started,
        )

        stage = "отправка аудио"
        return send_file(
            RESPONSE_PATH,
            mimetype="audio/wav",
        )

    except Exception as error:
        frame = traceback.extract_tb(error.__traceback__)[-1]
        app.logger.error("POST /api/chat: сбой на этапе «%s» (%s в %s:%d, %s)",
                         stage, type(error).__name__, Path(frame.filename).name, frame.lineno, frame.name)

        return jsonify({
            "success": False,
            "error": "Что-то пошло не так"
        }), 500


@app.route("/api/transcribe", methods=["POST"])
def transcribe():
    if os.getenv("JARVIS_ASR") != "gigaam":
        return jsonify(error="GigaAM выключен"), 503

    from gigaam_asr import InvalidAudio, MAX_AUDIO_BYTES, RecognizerBusy, transcribe_wav

    if request.mimetype != "audio/wav":
        return jsonify(error="Ожидается WAV"), 415
    if request.content_length is None or request.content_length > MAX_AUDIO_BYTES:
        return jsonify(error="Недопустимый размер записи"), 413
    started = perf_counter()
    try:
        text = transcribe_wav(request.get_data(cache=False))
    except InvalidAudio as error:
        return jsonify(error=str(error)), 400
    except RecognizerBusy:
        return jsonify(error="Распознавание занято"), 503
    except Exception as error:
        app.logger.error("GigaAM: ошибка распознавания (%s)", type(error).__name__)
        return jsonify(error="GigaAM недоступен"), 503
    app.logger.info("POST /api/transcribe [GigaAM-v4]: %.2f с", perf_counter() - started)
    return jsonify(text=text)


@app.route("/api/modules", methods=["POST"])
def add_module():
    data = request.get_json(silent=True) or {}

    required = ["module_id", "description", "endpoint", "tools"]
    if not all(k in data for k in required):
        return jsonify({
            "success": False,
            "error": "Invalid module"
        }), 400

    with REGISTRY_PATH.open("r", encoding="utf-8") as f:
        registry = json.load(f)

    for index, module in enumerate(registry):
        if module["module_id"] == data["module_id"]:
            registry[index] = data
            break
    else:
        registry.append(data)

    with REGISTRY_PATH.open("w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)

    return jsonify({"success": True})


if __name__ == "__main__":
    if os.getenv("JARVIS_ASR") == "gigaam" and is_running_from_reloader():
        from gigaam_asr import warm_up

        try:
            started = perf_counter()
            app.logger.info("Загрузка GigaAM-v4")
            warm_up()
            app.logger.info("GigaAM-v4 готов за %.2f с", perf_counter() - started)
        except Exception as error:
            app.logger.warning("Не удалось загрузить GigaAM-v4 (%s)", type(error).__name__)
    print("Запуск Системы J.A.R.V.I.S...")
    app.run(host="0.0.0.0", port=5000, debug=True)
