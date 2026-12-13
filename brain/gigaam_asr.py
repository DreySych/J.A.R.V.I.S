"""Локальное распознавание коротких команд через GigaAM-v4."""

import io
from math import gcd
from pathlib import Path
from threading import Lock
from typing import BinaryIO

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

MAX_AUDIO_BYTES = 4 * 1024 * 1024
MAX_AUDIO_SECONDS = 20
MODEL_CACHE = Path(__file__).resolve().parents[1] / "models" / "gigaam"
_lock = Lock()
_recognizer = None


class RecognizerBusy(Exception):
    """Модель уже обрабатывает другую команду."""


class InvalidAudio(ValueError):
    """Запись не соответствует формату голосовых команд."""


def _load_recognizer():
    import gigaam

    return gigaam.load_model(
        "v4_rnnt", download_root=str(MODEL_CACHE), streaming=True, future_context_ms=640,
    )


def _get_recognizer():
    global _recognizer
    if _recognizer is None:
        _recognizer = _load_recognizer()
    return _recognizer


def warm_up() -> None:
    """Загружает модель до обработки первой голосовой команды."""
    with _lock:
        _get_recognizer()


def transcribe_wav(wav_data: bytes) -> str:
    """Распознаёт звуковые данные без отправки аудио во внешние сервисы."""
    try:
        with sf.SoundFile(io.BytesIO(wav_data)) as wav:
            rate = wav.samplerate
            if (wav.format != "WAV" or wav.subtype != "PCM_16" or wav.channels != 1
                    or not 8000 <= rate <= 96000 or not 0 < wav.frames <= rate * MAX_AUDIO_SECONDS):
                raise InvalidAudio("Ожидается моно WAV PCM16 длительностью до 20 секунд")
            samples = wav.read(dtype="float32")
    except sf.LibsndfileError as error:
        raise InvalidAudio("Некорректный WAV") from error

    if not _lock.acquire(blocking=False):
        raise RecognizerBusy
    try:
        recognizer = _get_recognizer()
        import torch

        model_rate = recognizer.sample_rate
        if rate != model_rate:
            divisor = gcd(rate, model_rate)
            samples = resample_poly(samples, model_rate // divisor, rate // divisor)
        recognizer.reset_state()
        result = recognizer.transcribe_partial(torch.from_numpy(samples), final=True)
        return result["e2e"].text.strip()
    finally:
        _lock.release()


def transcribe_stream(stream: BinaryIO, rate: int) -> str:
    """Распознаёт поток моно PCM16, не ожидая окончания всей записи."""
    if not 8000 <= rate <= 96000:
        raise InvalidAudio("Неподдерживаемая частота дискретизации")
    if not _lock.acquire(blocking=False):
        raise RecognizerBusy
    try:
        recognizer = _get_recognizer()
        import torch

        model_rate = recognizer.sample_rate
        divisor = gcd(rate, model_rate)
        # 320 мс входного PCM. Полные блоки содержат целое число периодов
        # передискретизации при стандартных частотах микрофона.
        period = rate // divisor
        block_bytes = 2 * period * max(1, round(0.32 * rate / period))
        total_bytes = 0
        parts = []
        recognizer.reset_state()
        while chunk := stream.read(block_bytes):
            total_bytes += len(chunk)
            if len(chunk) % 2 or total_bytes > rate * 2 * MAX_AUDIO_SECONDS:
                raise InvalidAudio("Некорректный PCM16 или превышена длительность записи")
            samples = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768
            if rate != model_rate:
                samples = resample_poly(samples, model_rate // divisor, period)
            result = recognizer.transcribe_partial(torch.from_numpy(samples))
            parts.append(result["e2e"].text)
        if not total_bytes:
            raise InvalidAudio("Пустая запись")
        parts.append(recognizer.flush()["e2e"].text)
        return "".join(parts).strip()
    finally:
        _lock.release()


if __name__ == "__main__":
    warm_up()
    print("GigaAM-v4 готов к распознаванию")
