import io
import json
import logging
import math
import os
import re
import threading
import wave
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter

import numpy as np
import requests
import sounddevice as sd
import soundfile as sf
from dotenv import load_dotenv
from vosk import KaldiRecognizer, Model

from visualizer import NCSVisualizer


BASE_DIR = Path(__file__).resolve().parent

MODEL_PATH = (
    BASE_DIR.parent
    / "models"
    / "vosk"
    / "vosk-model-small-ru-0.22"
)

AUDIO_DIR = BASE_DIR / "audio"
AUDIO_DIR.mkdir(exist_ok=True)

RESPONSE_PATH = AUDIO_DIR / "response.wav"
REQUEST_SIGNAL_PATH = BASE_DIR / "alert.mp3"

SERVER_URL = "http://localhost:5000/api/chat"

INPUT_DEVICE_ID = 1
OUTPUT_DEVICE_ID = None

BLOCK_SECONDS = 0.25
SILENCE_RMS = 500
SILENCE_SECONDS = 2
MAX_COMMAND_SECONDS = 15

WAKE_WORDS = ("джарвис", "жарвис", "джарвиз")
ASR_WAKE_WORD = re.compile(r"^(?:(?:эй|hey)[\s,]+)?(?:джарвис|жарвис|джарвиз|jarvis)\b[\s,.!:?—-]*", re.I)

AMPLITUDE_GAIN = 6.5

stop_event = threading.Event()
is_busy = threading.Event()
busy_lock = threading.Lock()

visualizer = None
logger = logging.getLogger("jarvis.speaker")


@contextmanager
def timed_stage(name):
    """Записывает начало и длительность этапа, включая сбои."""
    started = perf_counter()
    logger.info("%s — начало", name)
    try:
        yield
    except Exception as error:
        logger.warning("%s — сбой через %.3f с (%s)", name, perf_counter() - started, error)
        raise
    else:
        logger.info("%s — %.3f с", name, perf_counter() - started)


def has_wake_word(text):
    return any(word in text for word in WAKE_WORDS)


def text_after_wake(text):
    for word in WAKE_WORDS:
        if word in text:
            return text.split(word, 1)[1].strip()

    return ""


def is_valid_command(text):
    punctuation = " \t\r\n.,!?;:—-«»\"'"
    normalized = text.casefold().strip(punctuation)

    if not normalized:
        return False

    return not all(
        word.strip(punctuation) in WAKE_WORDS
        for word in normalized.split()
    )


def screen_glow(enabled=True):
    visualizer.set_listening(enabled)


def play_request_signal():
    """Запускает короткий сигнал параллельно с запросом к серверу."""
    try:
        with timed_stage("Подготовка и запуск сигнала"):
            audio, rate = sf.read(REQUEST_SIGNAL_PATH, dtype="float32")
            sd.play(audio, samplerate=rate, device=OUTPUT_DEVICE_ID, blocking=False)
        logger.info("Длительность записи сигнала — %.3f с", len(audio) / rate)
        return True
    except (OSError, RuntimeError, sd.PortAudioError, ValueError):
        return False


def speak(audio_path):
    preparation_started = perf_counter()
    data, rate = sf.read(
        audio_path,
        dtype="float32",
        always_2d=True,
    )

    if len(data) == 0:
        logger.warning("Ответ содержит пустое аудио")
        return

    envelope_frames = max(1, int(rate * 0.015))

    envelope = []

    for start in range(0, len(data), envelope_frames):
        chunk = data[start:start + envelope_frames]

        rms = math.sqrt(
            float(np.mean(chunk * chunk))
        )

        # Мягкое ограничение пиков сохраняет реакцию на тихие слоги.
        envelope.append(math.tanh(rms * AMPLITUDE_GAIN))

    envelope = np.asarray(envelope, dtype=np.float32)
    # Симметричное сглаживание убирает короткие пики без сдвига огибающей.
    weights = np.array([1, 2, 3, 4, 5, 4, 3, 2, 1], dtype=np.float32) / 25
    envelope = np.convolve(np.pad(envelope, 4, mode="edge"), weights, mode="valid")
    logger.info("Подготовка аудио и огибающей — %.3f с, длительность записи — %.3f с",
                perf_counter() - preparation_started, len(data) / rate)

    finished = threading.Event()

    position = 0

    playback = (0, 0.0)

    def audio_callback(outdata, frames, timing, status):
        nonlocal position, playback

        outdata.fill(0)

        if stop_event.is_set():
            raise sd.CallbackAbort

        count = min(frames, len(data) - position)

        if count > 0:
            outdata[:count] = data[
                position:position + count
            ]

        playback = (position, float(timing.outputBufferDacTime))

        position += count

        if position >= len(data):
            raise sd.CallbackStop

    started_playback = False
    stream_started = perf_counter()
    try:
        with sd.OutputStream(
            samplerate=rate,
            channels=data.shape[1],
            dtype="float32",
            device=OUTPUT_DEVICE_ID,
            callback=audio_callback,
            finished_callback=finished.set,
        ) as stream:
            while not finished.wait(0.01):
                if stop_event.is_set():
                    stream.abort()
                    break

                sample_position, output_time = playback

                if output_time == 0.0:
                    continue

                audible_position = (
                    sample_position
                    + (stream.time - output_time) * rate
                )

                if audible_position < 0:
                    amplitude = 0.0
                else:
                    if not started_playback:
                        logger.info("От открытия аудиопотока до начала звука — %.3f с",
                                    perf_counter() - stream_started)
                        screen_glow(False)
                        visualizer.set_waiting(False)
                        started_playback = True

                    # Отсчёт огибающей соответствует середине окна RMS.
                    phase = max(0.0, audible_position / envelope_frames - 0.5)
                    index = min(int(phase), len(envelope) - 1)
                    following = min(index + 1, len(envelope) - 1)
                    amplitude = float(envelope[index]) + (phase - index) * (
                        float(envelope[following]) - float(envelope[index])
                    )

                visualizer.set_amplitude(amplitude)

    finally:
        visualizer.set_amplitude(0.0)


def ask_brain(query):
    try:
        logger.info("Отправка команды на %s: %r", SERVER_URL, query)
        with timed_stage(f"POST {SERVER_URL}"):
            response = requests.post(
                SERVER_URL,
                json={"text": query},
                timeout=(2, 60),
            )
            response.raise_for_status()

    except requests.RequestException:
        return None

    if stop_event.is_set():
        return None

    content_type = response.headers.get(
        "Content-Type", ""
    ).lower()

    if not content_type.startswith("audio/"):
        logger.warning("Сервер вернул ответ без аудио (%s)", content_type or "тип не указан")
        return None

    with timed_stage("Сохранение ответа"):
        RESPONSE_PATH.write_bytes(response.content)

    return RESPONSE_PATH


def cook(query):
    started = perf_counter()
    try:
        logger.info("Обработка запроса — начало")

        visualizer.set_waiting(True)
        signal_started = play_request_signal()
        try:
            audio_path = ask_brain(query)
        finally:
            if signal_started:
                try:
                    with timed_stage("Ожидание окончания сигнала после HTTP"):
                        sd.wait()
                except sd.PortAudioError:
                    pass

        if audio_path and not stop_event.is_set():
            with timed_stage("Озвучка ответа"):
                speak(audio_path)

    except Exception:
        logger.exception("Ошибка обработки ответа")

    finally:
        visualizer.set_amplitude(0.0)
        screen_glow(False)
        visualizer.set_waiting(False)
        logger.info("Обработка запроса — всего %.3f с", perf_counter() - started)
        is_busy.clear()


def cook_async(query):
    with busy_lock:
        if is_busy.is_set() or stop_event.is_set():
            return

        is_busy.set()

    threading.Thread(
        target=cook,
        args=(query,),
        daemon=True,
    ).start()


def transcribe_command(blocks, rate):
    """Отправляет запись команды на ноутбук с GigaAM."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        file.writeframes(b"".join(blocks))
    try:
        with timed_stage("Распознавание команды GigaAM"):
            response = requests.post(
                SERVER_URL.rsplit("/", 1)[0] + "/transcribe",
                data=buffer.getvalue(),
                headers={"Content-Type": "audio/wav"},
                timeout=(2, 8),
            )
            response.raise_for_status()
            text = response.json().get("text", "").strip()
            wake = ASR_WAKE_WORD.match(text)
            return text[wake.end():].strip() if wake else text
    except (requests.RequestException, ValueError, AttributeError):
        logger.warning("GigaAM недоступен. Используем распознавание Vosk.")
        return ""


def listen():
    if not MODEL_PATH.exists():
        raise FileNotFoundError(
            f"Нет модели Vosk: {MODEL_PATH}"
        )

    with timed_stage("Загрузка модели Vosk"):
        model = Model(str(MODEL_PATH))

    if stop_event.is_set():
        return

    mic = sd.query_devices(
        INPUT_DEVICE_ID,
        kind="input",
    )

    rate = int(mic["default_samplerate"])

    block_frames = int(rate * BLOCK_SECONDS)

    max_blocks = max(
        1,
        int(MAX_COMMAND_SECONDS / BLOCK_SECONDS),
    )

    wake = KaldiRecognizer(model, rate)
    command = None

    leftover = ""
    command_parts = []

    silence_blocks = 0
    blocks = 0

    was_busy = False
    use_gigaam = os.getenv("JARVIS_ASR") == "gigaam"
    recent_audio = deque(maxlen=math.ceil(4 / BLOCK_SECONDS))
    command_audio = []

    logger.info("Микрофон %s готов, жду слово активации", mic["name"])

    with sd.RawInputStream(
        samplerate=rate,
        blocksize=block_frames,
        dtype="int16",
        channels=1,
        device=INPUT_DEVICE_ID,
    ) as stream:
        while not stop_event.is_set():
            data, overflowed = stream.read(block_frames)

            if is_busy.is_set():
                was_busy = True
                continue

            if was_busy:
                wake = KaldiRecognizer(model, rate)
                command = None
                leftover = ""
                command_parts = []
                recent_audio.clear()
                command_audio = []
                silence_blocks = 0
                blocks = 0
                was_busy = False

                continue

            block = bytes(data)

            samples = np.frombuffer(
                block,
                dtype=np.int16,
            ).astype(np.float32)

            level = math.sqrt(
                float(np.mean(samples * samples))
            )

            if command is None:
                if use_gigaam:
                    recent_audio.append(block)
                if wake.AcceptWaveform(block):
                    text = json.loads(
                        wake.Result()
                    ).get("text", "")

                    if has_wake_word(text):
                        command_audio = list(recent_audio)
                        command_started = perf_counter()
                        logger.info("Слово активации распознано, начало записи команды")
                        screen_glow(True)

                        command = KaldiRecognizer(
                            model,
                            rate,
                        )

                        leftover = text_after_wake(text)
                        command_parts = []

                        silence_blocks = 0
                        blocks = 0
                    recent_audio.clear()

                continue

            if use_gigaam:
                command_audio.append(block)
            if command.AcceptWaveform(block):
                part = json.loads(
                    command.Result()
                ).get("text", "")

                if part:
                    command_parts.append(part)

            blocks += 1

            if level > SILENCE_RMS:
                silence_blocks = 0
            else:
                silence_blocks += 1

            finished = (
                silence_blocks * BLOCK_SECONDS
                >= SILENCE_SECONDS
                or blocks >= max_blocks
            )

            if not finished:
                continue

            tail = json.loads(
                command.FinalResult()
            ).get("text", "")

            query = " ".join(
                part
                for part in (
                    leftover,
                    *command_parts,
                    tail,
                )
                if part
            ).strip()
            request_text = "Джарвис " + query
            if use_gigaam:
                recognized = transcribe_command(command_audio, rate)
                if is_valid_command(recognized):
                    query = request_text = recognized
                command_audio = []

            command = None
            leftover = ""
            command_parts = []

            silence_blocks = 0
            blocks = 0

            wake = KaldiRecognizer(model, rate)

            valid = is_valid_command(query)
            logger.info("Запись и распознавание команды — %.3f с (%s)",
                        perf_counter() - command_started, "принята" if valid else "пустая")
            if valid:
                cook_async(request_text)
            else:
                screen_glow(False)


def listener_worker():
    try:
        listen()

    except Exception:
        logger.exception("Ошибка микрофона или Vosk")

    finally:
        screen_glow(False)


if __name__ == "__main__":
    load_dotenv(BASE_DIR.parent / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    visualizer = NCSVisualizer(
        window_size=600,
        render_size=600,
        dot_count=64,
        fps=30,
        listening_scale=1.24,
        speech_reaction=0.26,
        speech_response=(9, 7),
    )

    visualizer.demo_mode = False

    listener_thread = threading.Thread(
        target=listener_worker,
        daemon=True,
    )

    listener_thread.start()

    try:
        visualizer.run(shortcuts_enabled=False)

    finally:
        stop_event.set()
        listener_thread.join(timeout=1.0)
