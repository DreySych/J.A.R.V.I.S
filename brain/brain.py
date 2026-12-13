from flask import Flask, Response, request, jsonify, send_file
from werkzeug.serving import is_running_from_reloader
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter
import base64
import os
import re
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
SENTENCE_END = re.compile(r"""[.!?…]+["'»”)]*(?=\s|$)""")
ABBREVIATION = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|т|д|п|г|ул|им)\.$", re.I)


@app.route("/api/test", methods=["GET"])
def test_endpoint():
    return jsonify({
        "status": "ok",
        "message": "J.A.R.V.I.S. готов к работе"
    })


def first_complete_sentence(text: str) -> str:
    """Выделяет первую фразу из накопленных фрагментов модели."""
    for boundary in SENTENCE_END.finditer(text):
        prefix = text[:boundary.end()].strip()
        if boundary.group().startswith("."):
            before_period = text[:boundary.start()]
            if (ABBREVIATION.search(before_period + ".")
                    or re.search(r"\b[^\W\d_]\Z", before_period)
                    or (boundary.end() == len(text) and before_period[-1:].isdigit())):
                continue
        if any(char.isalnum() for char in prefix):
            return prefix
    return ""


def stream_chat(user_text: str, *, chunked_audio: bool, live_audio: bool = False):
    """Передаёт фрагменты текста сразу и готовый WAV после синтеза."""
    events = SimpleQueue()
    disconnected = Event()

    def encode_audio(text: str, language: str) -> str:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "response.wav"
            synthesize_wav(text, path, language=language)
            return base64.b64encode(path.read_bytes()).decode("ascii")

    def generate_answer():
        started = perf_counter()
        stage = "обращение к агенту"
        pending = ""
        first_sentence = ""
        first_worker = None
        first_sent = False
        phrases = SimpleQueue()
        draft = ""
        sent_chars = 0
        live_failed = False

        def synthesize_live():
            nonlocal first_sent, live_failed

            def on_pcm(samples):
                nonlocal first_sent
                if disconnected.is_set():
                    raise ConnectionAbortedError("Клиент отключился")
                if not first_sent:
                    app.logger.info("Fish Audio: первый блок PCM за %.2f с", perf_counter() - started)
                    first_sent = True
                events.put({"type": "audio_pcm", "rate": RATE,
                            "pcm": base64.b64encode(samples).decode("ascii")})

            try:
                from fish_stream import RATE, stream_pcm

                stream_pcm(phrases, on_pcm)
            except Exception as error:
                live_failed = True
                app.logger.warning("Fish Audio PCM: сбой %s первого блока (%s)",
                                   "после" if first_sent else "до", type(error).__name__)

        def synthesize_first():
            nonlocal first_sent
            try:
                audio = encode_audio(first_sentence, detect_tts_language(first_sentence))
                events.put({"type": "audio_chunk", "wav": audio})
                first_sent = True
                app.logger.info("POST /api/chat: аудио первой фразы готово за %.2f с", perf_counter() - started)
            except Exception as error:
                app.logger.warning("Сбой синтеза первой фразы (%s). Будет озвучен полный ответ.",
                                   type(error).__name__)

        def on_text(delta):
            nonlocal pending, first_sentence, first_worker, draft, sent_chars
            if disconnected.is_set():
                raise ConnectionAbortedError("Клиент отключился")
            events.put({"type": "delta", "text": delta})
            if live_audio:
                draft += delta
                while sentence := first_complete_sentence(draft[sent_chars:]):
                    remaining_text = draft[sent_chars:]
                    sent_chars += len(remaining_text) - len(remaining_text.lstrip()) + len(sentence)
                    phrases.put(sentence)
                    if first_worker is None:
                        first_worker = Thread(target=synthesize_live, daemon=True)
                        first_worker.start()
            elif chunked_audio and first_worker is None:
                pending += delta
                first_sentence = first_complete_sentence(pending)
                if first_sentence:
                    first_worker = Thread(target=synthesize_first, daemon=True)
                    first_worker.start()

        try:
            answer = ask_jarvis(user_text, on_text=on_text)
            if disconnected.is_set():
                if live_audio:
                    phrases.put(None)
                if first_worker is not None:
                    first_worker.join()
                return
            agent_finished = perf_counter()
            events.put({"type": "text_done", "text": answer})
            stage = "синтез речи"
            answer = answer.strip()
            if live_audio:
                prefix = draft[:sent_chars].strip()
                tail = answer[len(prefix):].lstrip() if answer.startswith(prefix) else answer
                if tail:
                    phrases.put(tail)
                phrases.put(None)
                if first_worker is None and tail:
                    first_worker = Thread(target=synthesize_live, daemon=True)
                    first_worker.start()
                if first_worker is not None:
                    first_worker.join()
                if not first_sent and answer:
                    app.logger.warning("Fish Audio PCM не прислал аудио. Пробуем Fish Audio WAV.")
                    events.put({"type": "audio_chunk", "wav": encode_audio(answer, detect_tts_language(answer))})
                elif live_failed:
                    events.put({"type": "error", "message": "Синтез речи прервался"})
                events.put({"type": "audio_done"})
                return
            starts_with_first = bool(first_sentence and answer.startswith(first_sentence))
            remaining = answer[len(first_sentence):].lstrip() if starts_with_first else answer
            language = detect_tts_language(answer)
            audio = encode_audio(remaining, language) if remaining else None
            if first_worker is not None:
                first_worker.join()
                if starts_with_first and not first_sent:
                    audio = encode_audio(answer, language)
            if audio is not None:
                events.put({"type": "audio_chunk" if chunked_audio else "audio", "wav": audio})
            if chunked_audio:
                events.put({"type": "audio_done"})
            finished = perf_counter()
            app.logger.info("POST /api/chat [%s, поток]: агент %.2f с, всё аудио готово за %.2f с",
                            language, agent_finished - started, finished - started)
        except Exception as error:
            if first_worker is not None:
                if live_audio:
                    phrases.put(None)
                first_worker.join()
            app.logger.error("POST /api/chat (поток): сбой на этапе «%s» (%s)", stage, type(error).__name__)
            events.put({"type": "error", "message": f"Сбой на этапе «{stage}»"})
        finally:
            events.put(None)

    def events_as_lines():
        Thread(target=generate_answer, daemon=True).start()
        try:
            while (event := events.get()) is not None:
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            disconnected.set()

    return Response(
        events_as_lines(), mimetype="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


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
    if any(mime == "application/x-ndjson" and q > 0 for mime, q in request.accept_mimetypes):
        audio_mode = request.headers.get("X-Jarvis-Stream-Audio")
        live_audio = (audio_mode == "pcm" and bool(os.getenv("FISH_API_KEY", "").strip())
                      and os.getenv("JARVIS_EN_TTS") == os.getenv("JARVIS_RU_TTS") == "fish")
        return stream_chat(user_text, chunked_audio=audio_mode in ("1", "pcm"), live_audio=live_audio)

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


@app.route("/api/transcribe/stream", methods=["POST"])
def transcribe_audio_stream():
    if os.getenv("JARVIS_ASR") != "gigaam":
        return jsonify(error="GigaAM выключен"), 503

    from gigaam_asr import InvalidAudio, RecognizerBusy, transcribe_stream

    if request.mimetype != "application/octet-stream":
        return jsonify(error="Ожидается поток PCM16"), 415
    if request.content_length is None and not request.environ.get("wsgi.input_terminated"):
        return jsonify(error="Нужен поток HTTP с корректным завершением"), 411
    try:
        rate = int(request.headers.get("X-Audio-Sample-Rate", "0"))
    except ValueError:
        return jsonify(error="Некорректная частота дискретизации"), 400
    started = perf_counter()
    try:
        text = transcribe_stream(request.stream, rate)
    except InvalidAudio as error:
        return jsonify(error=str(error)), 400
    except RecognizerBusy:
        return jsonify(error="Распознавание занято"), 503
    except Exception as error:
        app.logger.error("Поток GigaAM: ошибка распознавания (%s)", type(error).__name__)
        return jsonify(error="GigaAM недоступен"), 503
    app.logger.info("POST /api/transcribe/stream [GigaAM-v4]: %.2f с вместе с записью", perf_counter() - started)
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
