from flask import Flask, request, jsonify, send_file
from pathlib import Path
from voice_load import synthesize_wav_silero
from voice_load_2 import synthesize_wav_piper
from jarvis_agent import ask_jarvis
from digit_normalize import normalize_for_tts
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
    try:
        response_text = ask_jarvis(user_text)
        stage = "нормализация текста"
        normalized_text = normalize_for_tts(response_text)

        stage = "синтез речи Piper"
        synthesize_wav_piper(normalized_text, str(RESPONSE_PATH))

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
    print("Запуск Системы J.A.R.V.I.S...")
    app.run(host="0.0.0.0", port=5000, debug=True)
