import base64
import io
import json
import logging
import math
import os
import re
import threading
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Full, Queue
from time import perf_counter
from urllib.parse import urlsplit

import numpy as np
import requests
import sounddevice as sd
import soundfile as sf
from dotenv import load_dotenv
from vosk import KaldiRecognizer, Model

from visualizer import NCSVisualizer
from barge_in import EchoCancellation, ReplyTask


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
GIGAAM_BLOCK_SECONDS = 0.1
GIGAAM_TRAILING_SILENCE = 0.6
GIGAAM_MIN_VOICED_SECONDS = 0.3
MAX_COMMAND_SECONDS = 15

WAKE_PATTERN = r"(?:(?:дж|ж)ар\s+ви[сз]|джарвис|жарвис|джарвиз|jarvis)"
ASR_WAKE_WORD = re.compile(rf"^(?:(?:эй|hey|привет|слушай)[\s,]+)?{WAKE_PATTERN}\b[\s,.!:?—-]*", re.I)
WAKE_IN_TEXT = re.compile(rf"\b{WAKE_PATTERN}\b[\s,.!:?—-]*", re.I)
WAKE_GRAMMAR = ("джарвис", "эй джарвис", "джар вис", "жар вис", "джар виз", "жар виз",
                "джервис", "слушай", "сервис", "[unk]")
WAKE_GRAMMAR_MATCH = re.compile(r"^(?:эй )?джарвис(?: \[unk\])?$")
WAKE_DECOY = re.compile(r"\b(?:сервис\w*|денис\w*)\b", re.I)

AMPLITUDE_GAIN = 6.5

stop_event = threading.Event()
is_busy = threading.Event()
busy_lock = threading.Lock()
active_reply = None
barge_in_enabled = False
echo_cancellation = EchoCancellation()

visualizer = None
logger = logging.getLogger("jarvis.speaker")


def audio_device_from_env(name: str, default: str) -> int | str | None:
    """Читает индекс, имя или системное аудиоустройство из окружения."""
    value = os.getenv(name, default).strip()
    if value.casefold() in ("", "default"):
        return None
    if value.isdecimal():
        return int(value)
    return value


def configure_client() -> None:
    """Загружает адрес ноутбука и аудиоустройства из .env в корне проекта."""
    global SERVER_URL, INPUT_DEVICE_ID, OUTPUT_DEVICE_ID
    load_dotenv(BASE_DIR.parent / ".env")
    url = os.getenv("JARVIS_SERVER_URL", "http://localhost:5000/api/chat").strip().rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.path != "/api/chat" or parsed.query or parsed.fragment
            or parsed.username or parsed.password):
        raise ValueError("JARVIS_SERVER_URL должен иметь вид http://адрес-ноутбука:5000/api/chat")
    # Проверяем порт до запуска микрофона и окна.
    parsed.port
    SERVER_URL = url
    INPUT_DEVICE_ID = audio_device_from_env("JARVIS_INPUT_DEVICE", "1")
    OUTPUT_DEVICE_ID = audio_device_from_env("JARVIS_OUTPUT_DEVICE", "default")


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
    return WAKE_IN_TEXT.search(text) is not None


def text_after_wake(text):
    match = WAKE_IN_TEXT.search(text)
    return text[match.end():].strip() if match else ""


def is_valid_command(text):
    punctuation = " \t\r\n.,!?;:—-«»\"'"
    normalized = text.casefold().strip(punctuation)

    if not normalized:
        return False

    while match := ASR_WAKE_WORD.match(normalized):
        normalized = normalized[match.end():].strip(punctuation)
    return bool(normalized)


class WakeDetector:
    """Сверяет свободное распознавание с отдельным словарём активации."""

    def __init__(self, model, rate, block_seconds):
        self.general = KaldiRecognizer(model, rate)
        grammar = [phrase for phrase in WAKE_GRAMMAR
                   if all(model.vosk_model_find_word(word) >= 0 for word in phrase.split())]
        self.keyword = KaldiRecognizer(model, rate, json.dumps(grammar, ensure_ascii=False))
        self.confirm_blocks = math.ceil(0.3 / block_seconds)
        self.matches = 0

    def accept(self, block):
        """Возвращает совпадение, признак конца фразы и источник совпадения."""
        complete = self.general.AcceptWaveform(block)
        result = self.general.Result() if complete else self.general.PartialResult()
        text = json.loads(result).get("text" if complete else "partial", "")
        keyword_complete = self.keyword.AcceptWaveform(block)
        result = self.keyword.Result() if keyword_complete else self.keyword.PartialResult()
        candidate = json.loads(result).get("text" if keyword_complete else "partial", "")
        self.matches = self.matches + 1 if WAKE_GRAMMAR_MATCH.fullmatch(candidate) else 0
        if has_wake_word(text):
            return text, complete, True
        if self.matches >= self.confirm_blocks and not WAKE_DECOY.search(text):
            return candidate, complete, False
        if complete:
            self.matches = 0
            if text or candidate:
                logger.info("Слово активации не распознано. Итог Vosk: %r, кандидат словаря активации: %r",
                            text or "нет текста", candidate or "нет кандидата")
        return "", complete, False


def screen_glow(enabled=True):
    visualizer.set_listening(enabled)


def play_request_signal():
    """Запускает короткий сигнал параллельно с запросом к серверу."""
    try:
        with timed_stage("Подготовка и запуск сигнала"):
            audio, rate = sf.read(REQUEST_SIGNAL_PATH, dtype="float32")
            sd.play(audio, samplerate=rate, device=OUTPUT_DEVICE_ID, blocking=False)
            signal_stream = sd.get_stream()
            echo_cancellation.render(audio, rate, perf_counter() + signal_stream.latency)
        logger.info("Длительность записи сигнала — %.3f с", len(audio) / rate)
        return True
    except (OSError, RuntimeError, sd.PortAudioError, ValueError):
        return False


def speak(audio_path, speech_ended=None, task=None):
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

        if (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
            raise sd.CallbackAbort

        count = min(frames, len(data) - position)

        if count > 0:
            outdata[:count] = data[
                position:position + count
            ]

        playback = (position, float(timing.outputBufferDacTime))
        echo_cancellation.render(outdata, rate,
                                 perf_counter() + timing.outputBufferDacTime - timing.currentTime)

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
                if (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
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
                        if speech_ended is not None:
                            logger.info("От конца фразы до начала озвучки — %.3f с",
                                        perf_counter() - speech_ended)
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
        if task is None or not task.cancelled.is_set():
            visualizer.set_amplitude(0.0)


def speak_pcm(audio_queue, rate, speech_ended, task=None):
    """Воспроизводит блоки PCM через один аудиопоток с коротким буфером."""
    pending = deque()
    buffered_samples = 0
    ended = False
    while buffered_samples < rate * 0.12 and not (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
        try:
            packet = audio_queue.get(timeout=0.05)
        except Empty:
            continue
        if packet is None:
            ended = True
            break
        samples = np.frombuffer(packet, dtype="<i2")
        pending.append(samples)
        buffered_samples += len(samples)
    if not pending or (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
        return

    finished = threading.Event()
    first_dac_time = None
    amplitude_timeline = deque()
    underflows = 0

    def callback(outdata, frames, timing, status):
        nonlocal ended, first_dac_time, underflows
        if (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
            raise sd.CallbackAbort
        output = outdata[:, 0]
        output.fill(0)
        written = 0
        while written < frames:
            if not pending:
                if ended:
                    break
                try:
                    packet = audio_queue.get_nowait()
                except Empty:
                    underflows += 1
                    break
                if packet is None:
                    ended = True
                    break
                pending.append(np.frombuffer(packet, dtype="<i2"))
            samples = pending.popleft()
            count = min(len(samples), frames - written)
            output[written:written + count] = samples[:count]
            written += count
            if count < len(samples):
                pending.appendleft(samples[count:])
        if first_dac_time is None and written:
            voiced = np.flatnonzero(np.abs(output[:written].astype(np.int32)) > 64)
            if voiced.size:
                first_dac_time = timing.outputBufferDacTime + voiced[0] / rate
        rms = np.linalg.norm(output.astype(np.float32)) / (math.sqrt(frames) * 32768)
        echo_cancellation.render(output, rate,
                                 perf_counter() + timing.outputBufferDacTime - timing.currentTime)
        amplitude_timeline.append((timing.outputBufferDacTime + frames / (2 * rate),
                                   math.tanh(rms * AMPLITUDE_GAIN)))
        if ended and not pending:
            raise sd.CallbackStop

    announced = False
    with sd.OutputStream(samplerate=rate, channels=1, dtype="int16", device=OUTPUT_DEVICE_ID,
                         blocksize=rate // 50, callback=callback, finished_callback=finished.set) as stream:
        while not finished.is_set():
            if (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
                stream.abort()
                break
            if not announced and first_dac_time is not None:
                delay = first_dac_time - stream.time
                if delay <= 0:
                    if speech_ended is not None:
                        logger.info("От конца фразы до начала озвучки — %.3f с",
                                    perf_counter() - speech_ended + delay)
                    screen_glow(False)
                    visualizer.set_waiting(False)
                    announced = True
            if announced:
                audible_time = stream.time
                while len(amplitude_timeline) > 1 and amplitude_timeline[1][0] <= audible_time:
                    amplitude_timeline.popleft()
                amplitude = 0.0
                if amplitude_timeline and amplitude_timeline[0][0] <= audible_time:
                    timestamp, amplitude = amplitude_timeline[0]
                    if len(amplitude_timeline) > 1:
                        next_time, next_amplitude = amplitude_timeline[1]
                        fraction = min(1.0, (audible_time - timestamp) / max(next_time - timestamp, 1e-6))
                        amplitude += fraction * (next_amplitude - amplitude)
                visualizer.set_amplitude(amplitude)
            finished.wait(0.01)
    if underflows:
        logger.info("Поток Fish Audio: буфер опустел в %d блоках воспроизведения", underflows)


def _read_chat_stream(response, speech_ended, on_audio=None, task=None):
    """Показывает фрагменты ответа и возвращает готовое аудио."""
    printing = False
    try:
        for line in response.iter_lines(chunk_size=None):
            if (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
                return None
            if not line:
                continue
            event = json.loads(line)
            kind = event["type"]
            if kind == "delta":
                text = event["text"]
                if not printing and not any(char.isalnum() for char in text):
                    continue
                if not printing:
                    if speech_ended is not None:
                        logger.info("От конца фразы до первого текста LLM — %.3f с",
                                    perf_counter() - speech_ended)
                    print("J.A.R.V.I.S. › ", end="", flush=True)
                    printing = True
                print(text, end="", flush=True)
            elif kind == "text_done":
                if printing:
                    print(flush=True)
                    printing = False
                else:
                    print("J.A.R.V.I.S. › " + event["text"], flush=True)
                if speech_ended is not None:
                    logger.info("От конца фразы до готового текста ответа — %.3f с",
                                perf_counter() - speech_ended)
            elif kind == "audio":
                return base64.b64decode(event["wav"], validate=True)
            elif kind == "audio_chunk" and on_audio is not None:
                on_audio(base64.b64decode(event["wav"], validate=True))
            elif kind == "audio_pcm" and on_audio is not None:
                pcm = base64.b64decode(event["pcm"], validate=True)
                if pcm and len(pcm) % 2 == 0:
                    on_audio(pcm, rate=int(event["rate"]))
            elif kind == "audio_done":
                return None
            elif kind == "error":
                logger.warning("Сервер прервал ответ: %s", event["message"])
                return None
        logger.warning("Поток завершился без WAV")
        return None
    finally:
        if printing:
            print(flush=True)


def ask_brain(query, speech_ended=None, on_audio=None, task=None):
    try:
        logger.info("Отправка команды на %s: %r", SERVER_URL, query)
        accept = "audio/wav" if os.getenv("JARVIS_LLM_STREAM") == "0" else "application/x-ndjson"
        headers = {"Accept": accept}
        if on_audio is not None and accept == "application/x-ndjson":
            headers["X-Jarvis-Stream-Audio"] = "pcm"
        with timed_stage(f"POST {SERVER_URL}"):
            with requests.post(
                SERVER_URL,
                json={"text": query},
                headers=headers,
                timeout=(2, 60),
                stream=True,
            ) as response:
                if task is not None:
                    task.response = response
                    if task.cancelled.is_set():
                        return None
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").partition(";")[0].lower()
                if content_type == "application/x-ndjson":
                    audio = _read_chat_stream(response, speech_ended, on_audio, task)
                elif content_type.startswith("audio/"):
                    audio = response.content
                else:
                    logger.warning("Неожиданный тип ответа сервера: %s", content_type or "не указан")
                    return None
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None

    if not audio or (stop_event.is_set() or (task is not None and task.cancelled.is_set())):
        return None

    with timed_stage("Сохранение ответа"):
        RESPONSE_PATH.write_bytes(audio)

    return RESPONSE_PATH


def wait_for_request_signal(signal_started):
    if signal_started:
        try:
            with timed_stage("Ожидание окончания сигнала запроса"):
                sd.wait()
        except sd.PortAudioError:
            pass


def cook(query, speech_ended=None, task=None):
    task = task or ReplyTask()
    started = perf_counter()
    try:
        if task.cancelled.is_set():
            return
        logger.info("Обработка запроса — начало")

        visualizer.set_waiting(True)
        signal_started = play_request_signal()
        audio_queue = Queue()
        player = None

        def play_chunks(rate):
            first = True
            try:
                if task.cancelled.is_set():
                    return
                if rate is not None:
                    if signal_started:
                        sd.stop()
                    speak_pcm(audio_queue, rate, speech_ended, task)
                    return
                wait_for_request_signal(signal_started)
                while (audio := audio_queue.get()) is not None and not stop_event.is_set() and not task.cancelled.is_set():
                    speak(io.BytesIO(audio), speech_ended if first else None, task)
                    first = False
            except Exception:
                logger.exception("Ошибка потоковой озвучки")

        def queue_audio(audio, rate=None):
            nonlocal player
            if task.cancelled.is_set():
                return
            audio_queue.put_nowait(audio)
            if player is None:
                if speech_ended is not None:
                    logger.info("От конца фразы до получения первого аудио — %.3f с",
                                perf_counter() - speech_ended)
                player = threading.Thread(target=play_chunks, args=(rate,), daemon=True)
                player.start()

        try:
            audio_path = ask_brain(query, speech_ended, on_audio=queue_audio, task=task)
        finally:
            if player is None and not task.cancelled.is_set():
                wait_for_request_signal(signal_started)
            elif player is not None:
                audio_queue.put_nowait(None)
                player.join()

        if audio_path and not stop_event.is_set() and not task.cancelled.is_set():
            with timed_stage("Озвучка ответа"):
                speak(audio_path, speech_ended, task)

    except Exception:
        logger.exception("Ошибка обработки ответа")

    finally:
        with busy_lock:
            if active_reply is task and not task.cancelled.is_set():
                visualizer.set_amplitude(0.0)
                screen_glow(False)
                visualizer.set_waiting(False)
                is_busy.clear()
        logger.info("Обработка запроса — всего %.3f с", perf_counter() - started)


def cook_async(query, speech_ended=None):
    global active_reply
    with busy_lock:
        if is_busy.is_set() or stop_event.is_set():
            return

        task = ReplyTask()
        active_reply = task
        is_busy.set()

    threading.Thread(
        target=cook,
        args=(query, speech_ended, task),
        daemon=True,
    ).start()


class CommandStream:
    """Передаёт PCM на сервер параллельно с захватом микрофона."""

    def __init__(self, blocks, rate):
        self.rate = rate
        self.blocks = Queue()
        self.finished = threading.Event()
        self.text = ""
        for block in blocks:
            self.push(block)
        threading.Thread(target=self._send, daemon=True).start()

    def push(self, block):
        if not self.finished.is_set():
            self.blocks.put_nowait(block)

    def _packets(self):
        while not stop_event.is_set():
            try:
                block = self.blocks.get(timeout=3)
            except Empty:
                return
            if block is None:
                return
            yield block

    def _send(self):
        try:
            response = requests.post(
                SERVER_URL.rsplit("/", 1)[0] + "/transcribe/stream",
                data=self._packets(),
                headers={"Content-Type": "application/octet-stream", "X-Audio-Sample-Rate": str(self.rate)},
                timeout=(1, 2),
            )
            response.raise_for_status()
            text = response.json().get("text", "").strip()
            wake = ASR_WAKE_WORD.match(text)
            self.text = text[wake.end():].strip() if wake else text
        except (requests.RequestException, ValueError, AttributeError) as error:
            logger.warning("Поток GigaAM завершился ошибкой (%s)", type(error).__name__)
        finally:
            self.finished.set()

    def finish(self):
        self.push(None)
        if not self.finished.wait(1.2):
            logger.warning("GigaAM не успел завершить фразу. Используем Vosk.")
            return ""
        return self.text


def listen():
    global barge_in_enabled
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

    capture_rate = int(mic["default_samplerate"])
    barge_in_enabled = echo_cancellation.enable()
    rate = echo_cancellation.RATE if barge_in_enabled else capture_rate

    use_gigaam = os.getenv("JARVIS_ASR") == "gigaam"
    block_seconds = GIGAAM_BLOCK_SECONDS if use_gigaam or barge_in_enabled else BLOCK_SECONDS
    block_frames = int(capture_rate * block_seconds)

    max_blocks = max(
        1,
        math.ceil(MAX_COMMAND_SECONDS / block_seconds),
    )

    wake = WakeDetector(model, rate, block_seconds)
    command = None
    command_with_wake = None

    command_parts = []
    parts_with_wake = []

    silence_blocks = 0
    blocks = 0

    was_busy = False
    recent_audio = deque(maxlen=math.ceil(4 / block_seconds))
    command_stream = None

    logger.info("Микрофон %s готов, жду слово активации", mic["name"])

    microphone_blocks = Queue(maxsize=30)

    def capture(indata, frames, timing, status):
        timestamp = perf_counter() + timing.inputBufferAdcTime - timing.currentTime
        packet = (bytes(indata), timestamp, bool(status))
        try:
            microphone_blocks.put_nowait(packet)
        except Full:
            # После разрыва захвата сбрасываем гипотезу, чтобы не склеивать разные фразы.
            try:
                microphone_blocks.get_nowait()
            except Empty:
                pass
            microphone_blocks.put_nowait((packet[0], timestamp, True))

    with sd.RawInputStream(
        samplerate=capture_rate,
        blocksize=block_frames,
        dtype="int16",
        channels=1,
        device=INPUT_DEVICE_ID,
        callback=capture,
    ) as stream:
        while not stop_event.is_set():
            try:
                data, capture_time, overflowed = microphone_blocks.get(timeout=0.1)
            except Empty:
                continue

            busy = is_busy.is_set()
            if busy and not barge_in_enabled:
                was_busy = True
                continue

            if busy != was_busy and command is None:
                wake = WakeDetector(model, rate, block_seconds)
                command = None
                command_with_wake = None
                command_parts = []
                parts_with_wake = []
                recent_audio.clear()
                command_stream = None
                silence_blocks = 0
                blocks = 0
                was_busy = busy

            block = bytes(data)
            if echo_cancellation.processor is not None:
                try:
                    block = echo_cancellation.process(block, capture_rate, capture_time)
                except Exception as error:
                    logger.error("Ошибка AEC3 (%s). Перебивание выключено до перезапуска клиента",
                                 type(error).__name__)
                    barge_in_enabled = False
                    echo_cancellation.close()
                    wake = WakeDetector(model, rate, block_seconds)
                    recent_audio.clear()
                    continue
            elif rate != capture_rate:
                samples = np.frombuffer(block, dtype="<i2").astype(np.float32)
                block = echo_cancellation._resample(samples, capture_rate).clip(-32768, 32767).astype("<i2").tobytes()
            if overflowed:
                logger.warning("Пропущены аудиоблоки микрофона, сбрасываем детектор обращения")
                wake = WakeDetector(model, rate, block_seconds)
                recent_audio.clear()

            samples = np.frombuffer(
                block,
                dtype=np.int16,
            ).astype(np.float32)

            level = math.sqrt(
                float(np.mean(samples * samples))
            )

            if command is None:
                # Тихий остаток эха не должен превращаться в обращение из узкого словаря.
                if busy and level < SILENCE_RMS:
                    block = bytes(len(block))
                recent_audio.append(block)
                text, complete, general_match = wake.accept(block)
                if text:
                    if busy:
                        with busy_lock:
                            if active_reply is not None:
                                active_reply.cancel()
                            is_busy.clear()
                        sd.stop()
                        visualizer.set_amplitude(0.0)
                        visualizer.set_waiting(False)
                        was_busy = False
                        logger.info("Ответ прерван по слову активации, принимаю новую команду")
                    command_started = perf_counter()
                    last_speech = command_started
                    logger.info("Слово активации распознано (%s), начало записи команды",
                                "основной словарь" if general_match else "словарь активации")
                    screen_glow(True)

                    command = wake.general if general_match else KaldiRecognizer(model, rate)
                    command_with_wake = wake.general if not general_match and not complete else None
                    heard_command = general_match and bool(text_after_wake(text))
                    voiced_blocks = 0
                    command_parts = [text] if general_match and complete else []
                    if use_gigaam:
                        command_stream = CommandStream(recent_audio, rate)

                    silence_blocks = 0
                    blocks = 0
                if complete or command is not None:
                    recent_audio.clear()

                continue

            if command_stream is not None:
                command_stream.push(block)
            if command_with_wake is not None and command_with_wake.AcceptWaveform(block):
                parts_with_wake.append(json.loads(command_with_wake.Result()).get("text", ""))
            if command.AcceptWaveform(block):
                part = json.loads(
                    command.Result()
                ).get("text", "")

                if part:
                    command_parts.append(part)
                    heard_command |= is_valid_command(part)

            blocks += 1

            if level > SILENCE_RMS:
                silence_blocks = 0
                voiced_blocks += 1
                heard_command |= voiced_blocks * block_seconds >= GIGAAM_MIN_VOICED_SECONDS
                last_speech = perf_counter()
            else:
                silence_blocks += 1

            tail_seconds = GIGAAM_TRAILING_SILENCE if use_gigaam and heard_command else SILENCE_SECONDS
            finished = silence_blocks >= math.ceil(tail_seconds / block_seconds) or blocks >= max_blocks

            if not finished:
                continue

            endpoint_time = perf_counter()
            tail = json.loads(
                command.FinalResult()
            ).get("text", "")

            query = " ".join(
                part
                for part in (
                    *command_parts,
                    tail,
                )
                if part
            ).strip()
            if has_wake_word(query):
                query = text_after_wake(query)
            if command_with_wake is not None:
                parts_with_wake.append(json.loads(command_with_wake.FinalResult()).get("text", ""))
                # Сохраняем слова, произнесённые слитно с именем, если Vosk распознал границу.
                buffered_query = text_after_wake(" ".join(parts_with_wake))
                if buffered_query:
                    query = buffered_query
            request_text = "Джарвис " + query
            if command_stream is not None:
                recognized = command_stream.finish()
                if is_valid_command(recognized):
                    query = request_text = recognized
                else:
                    logger.info("Используем локальную расшифровку Vosk")
                command_stream = None
            logger.info("От последнего звука до текста — %.3f с (конец фразы %.3f с)",
                        perf_counter() - last_speech, endpoint_time - last_speech)

            command = None
            command_with_wake = None
            command_parts = []
            parts_with_wake = []

            silence_blocks = 0
            blocks = 0

            wake = WakeDetector(model, rate, block_seconds)

            valid = is_valid_command(query)
            logger.info("Запись и распознавание команды — %.3f с (%s)",
                        perf_counter() - command_started, "принята" if valid else "пустая")
            if valid:
                cook_async(request_text, last_speech)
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        configure_client()
    except ValueError as error:
        logger.error("Ошибка настройки клиента: %s", error)
        raise SystemExit(1)
    visualizer = NCSVisualizer(
        window_size=600,
        render_size=600,
        dot_count=64,
        fps=30,
        listening_scale=1.24,
        speech_reaction=0.34,
        speech_response=(24, 12),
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
        if active_reply is not None:
            active_reply.cancel()
        echo_cancellation.close()
