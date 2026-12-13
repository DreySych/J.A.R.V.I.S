from __future__ import annotations

from pathlib import Path
from threading import Lock
import io
import logging
import math
import os
import re
import wave
from time import perf_counter

import numpy as np
import requests
import soundfile as sf
import sounddevice as sd
from scipy.signal import butter, sosfilt

from piper import PiperVoice
from piper.config import SynthesisConfig
from digit_normalize import normalize_for_tts

BASE_DIR = Path(__file__).resolve().parent.parent
PIPER_MODEL_PATH = BASE_DIR / "models" / "piper" / "ru_RU-ruslan-medium.onnx"
JARVIS_MODEL_PATH = BASE_DIR / "models" / "piper" / "jarvis-medium.onnx"
JARVIS_HIGH_MODEL_PATH = JARVIS_MODEL_PATH.with_name("jarvis-high.onnx")
FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_JARVIS_VOICE_ID = "41f0953d7a6b4c078445c7e65d620eeb"
FISH_RETRY_STATUSES = {500, 502, 503, 504}

voice = PiperVoice.load(PIPER_MODEL_PATH)
_jarvis_voices: dict[Path, PiperVoice] = {}
_jarvis_lock = Lock()
logger = logging.getLogger(__name__)

SENTENCE_SPLIT = re.compile(r"(?<=[.,!?…])\s+")
ENGLISH_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
JARVIS_SYNTHESIS = SynthesisConfig(
    length_scale=1.24,
    noise_scale=0.53,
    noise_w_scale=0.65,
    volume=0.88,
)
CYRILLIC = re.compile(r"[А-Яа-яЁё]")
LATIN = re.compile(r"[A-Za-z]")


def detect_tts_language(text: str) -> str:
    """Выбирает язык озвучки по тексту ответа, включая русские ответы с латиницей."""
    return "en" if LATIN.search(text) and not CYRILLIC.search(text) else "ru"


def _voice_for_language(language: str, *, prefer_high: bool = False) -> PiperVoice:
    """Загружает английский голос при первом запросе и переиспользует его."""
    if language != "en":
        return voice

    model_path = JARVIS_MODEL_PATH
    high_config = JARVIS_HIGH_MODEL_PATH.with_suffix(".onnx.json")
    if prefer_high and JARVIS_HIGH_MODEL_PATH.is_file() and high_config.is_file():
        model_path = JARVIS_HIGH_MODEL_PATH
    with _jarvis_lock:
        if model_path not in _jarvis_voices:
            config = model_path.with_suffix(".onnx.json")
            missing = [path for path in (model_path, config) if not path.is_file()]
            if missing:
                logger.error("Голос Jarvis недоступен. Отсутствуют файлы: %s",
                             ", ".join(path.name for path in missing))
                raise FileNotFoundError("Не хватает файлов английского голоса Jarvis")
            _jarvis_voices[model_path] = PiperVoice.load(model_path, config_path=config)
        return _jarvis_voices[model_path]


def split_sentences(text, *, language="ru"):
    text = " ".join(text.split())
    if not text:
        return []

    splitter = ENGLISH_SENTENCE_SPLIT if language == "en" else SENTENCE_SPLIT
    parts = [part.strip() for part in splitter.split(text) if part.strip()]

    result = []
    for part in parts:
        if part[-1] not in ".,!?…":
            part += "."
        result.append(part)

    return result


def synthesize_sentence(sentence, piper_voice=voice, syn_config=None):
    buffer = io.BytesIO()

    with wave.open(buffer, "wb") as wav_file:
        piper_voice.synthesize_wav(sentence, wav_file, syn_config=syn_config)

    buffer.seek(0)
    samples, samplerate = sf.read(buffer, dtype="float32")

    return samples, samplerate


def _equalize_jarvis(audio, samplerate):
    """Ослабляет гул в нижней середине и выделяет согласные."""
    sections = list(butter(2, 85, btype="highpass", fs=samplerate, output="sos"))
    for frequency, gain_db, quality in ((360, -4.0, 0.9), (2600, 2.0, 1.0)):
        # Параметрический фильтр с пиком или провалом на заданной частоте.
        omega = 2 * math.pi * frequency / samplerate
        alpha = math.sin(omega) / (2 * quality)
        amplitude = 10 ** (gain_db / 40)
        middle = -2 * math.cos(omega)
        a0 = 1 + alpha / amplitude
        sections.append(np.array([
            1 + alpha * amplitude, middle, 1 - alpha * amplitude,
            a0, middle, 1 - alpha / amplitude,
        ]) / a0)

    equalized = sosfilt(sections, audio)
    peak = np.max(np.abs(equalized))
    if peak > 0.96:
        equalized *= 0.96 / peak
    return equalized


def synthesize_wav_piper(text, out_path, gap=0.25, tail=0.25, *, language="ru", prefer_high=False):
    sentences = split_sentences(text, language=language)

    if not sentences:
        raise ValueError("Пустой текст")
    piper_voice = _voice_for_language(language, prefer_high=prefer_high)
    syn_config = JARVIS_SYNTHESIS if language == "en" else None

    chunks = []
    samplerate = None

    for index, sentence in enumerate(sentences):
        samples, rate = synthesize_sentence(sentence, piper_voice, syn_config)

        if samplerate is None:
            samplerate = rate
        elif rate != samplerate:
            raise ValueError("Разная частота дискретизации: {0} и {1}".format(
                samplerate, rate
            ))

        chunks.append(samples)

        is_last = index == len(sentences) - 1
        pause = tail if is_last else gap
        chunks.append(np.zeros(int(samplerate * pause), dtype="float32"))

    audio = np.concatenate(chunks)
    if language == "en" and audio.size:
        audio = _equalize_jarvis(audio, samplerate)

    sf.write(str(out_path), audio, samplerate, subtype="PCM_16")


def _synthesize_fish_wav(text: str, out_path: str | Path, api_key: str) -> None:
    """Запрашивает и проверяет WAV от Fish Audio перед сохранением."""
    response = requests.post(
        FISH_TTS_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "model": os.getenv("FISH_TTS_MODEL", "s3-pro-free"),
        },
        json={
            "text": text,
            "reference_id": os.getenv("FISH_VOICE_ID", FISH_JARVIS_VOICE_ID),
            "format": "wav",
            "sample_rate": 24000,
            "latency": "balanced",
        },
        timeout=(2, 4),
        allow_redirects=False,
    )
    if response.status_code != 200:
        raise requests.HTTPError(response=response)
    with sf.SoundFile(io.BytesIO(response.content)) as wav_file:
        if wav_file.format != "WAV":
            raise ValueError("Fish Audio вернул неподдерживаемый формат")
        samples = wav_file.read(dtype="int16")
        samplerate = wav_file.samplerate
        if not samples.size:
            raise ValueError("Fish Audio вернул пустой WAV")
    sf.write(str(out_path), samples, samplerate, subtype="PCM_16")


def synthesize_wav(text: str, out_path: str | Path, *, language: str = "ru") -> None:
    """Выбирает Fish Audio и повторяет запрос при временном сбое перед переходом на Piper."""
    setting = {"en": "JARVIS_EN_TTS", "ru": "JARVIS_RU_TTS"}.get(language)
    use_fish = bool(setting and os.getenv(setting) == "fish" and text.strip())
    local_voice = "Руслан" if language == "ru" else "Jarvis"
    if use_fish:
        api_key = os.getenv("FISH_API_KEY", "").strip()
        if api_key:
            started = perf_counter()
            for attempt in (1, 2):
                try:
                    _synthesize_fish_wav(text, out_path, api_key)
                except (requests.RequestException, sf.LibsndfileError, ValueError) as error:
                    response = getattr(error, "response", None)
                    status = response.status_code if response is not None else None
                    reason = f"HTTP {status}" if status is not None else type(error).__name__
                    if attempt == 1 and (isinstance(error, (requests.Timeout, requests.ConnectionError))
                                         or status in FISH_RETRY_STATUSES):
                        logger.warning("Fish Audio WAV [%s]: %s. Повторяем запрос.", language, reason)
                        continue
                    logger.warning("Fish Audio WAV [%s]: %s за %.2f с. Используем Piper (%s).",
                                   language, reason, perf_counter() - started, local_voice)
                    break
                else:
                    logger.info("Озвучка Fish Audio заняла %.2f с", perf_counter() - started)
                    return
        else:
            logger.warning("Для Fish Audio не задан FISH_API_KEY. Используем Piper (%s).", local_voice)
    if language == "ru":
        text = normalize_for_tts(text)
    synthesize_wav_piper(text, out_path, language=language, prefer_high=use_fish and language == "en")


def play_wav(path):
    data, fs = sf.read(str(path), dtype="float32")
    sd.play(data, fs)
    sd.wait()


if __name__ == "__main__":
    out = "test.wav"

    text = (
        "Проверка связи, "
        "сэр. "
        "Системы работают штатно. "
        "Последняя запись сохранена, "
        "Я вас слушаю."
    )

    synthesize_wav_piper(text, out)
    play_wav(out)
