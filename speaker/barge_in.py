"""Отмена ответа и кроссплатформенное эхоподавление для перебивания."""

import logging
from collections import deque
from math import gcd
from queue import Empty, SimpleQueue
import threading

import numpy as np
from scipy.signal import resample_poly

logger = logging.getLogger("jarvis.speaker")


class ReplyTask:
    """Хранит отмену и ресурсы одного ответа, изолируя его от следующего."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.response = None

    def cancel(self):
        self.cancelled.set()
        if self.response is not None:
            threading.Thread(target=self.response.close, daemon=True).start()


class EchoCancellation:
    """Подавляет эхо AEC3 по опорному сигналу с временными метками аудиоустройств."""

    RATE = 16000

    def __init__(self):
        self.processor = None
        self.render_queue = SimpleQueue()
        self.reference = deque()

    def enable(self) -> bool:
        """Загружает один и тот же обработчик на Windows и Linux ARM64."""
        try:
            from pywebrtc_audio import AudioProcessor
            self.processor = AudioProcessor(sample_rate=self.RATE, echo_cancellation=True)
        except (ImportError, OSError, RuntimeError) as error:
            logger.warning("Перебивание выключено: AEC3 недоступен (%s). Установите pywebrtc-audio==0.2.0",
                           type(error).__name__)
            return False
        logger.info("Перебивание по имени включено, эхоподавление WebRTC AEC3")
        return True

    @staticmethod
    def _resample(samples: np.ndarray, rate: int) -> np.ndarray:
        """Приводит монофонический сигнал к частоте обработки AEC."""
        divisor = gcd(rate, EchoCancellation.RATE)
        if rate == EchoCancellation.RATE:
            return samples
        return resample_poly(samples, EchoCancellation.RATE // divisor, rate // divisor)

    def render(self, samples: np.ndarray, rate: int, timestamp: float) -> None:
        """Сохраняет копию выходного блока, не выполняя AEC внутри аудиоколбэка."""
        if self.processor is None:
            return
        mono = samples.mean(axis=1) if samples.ndim == 2 else samples
        if np.issubdtype(samples.dtype, np.integer):
            mono = mono.astype(np.float32) / 32768
        self.render_queue.put((timestamp, np.array(mono, dtype=np.float32, copy=True), rate))

    def process(self, block: bytes, rate: int, timestamp: float) -> bytes:
        """Очищает захват по синхронному сигналу динамика и возвращает PCM16 на 16 кГц."""
        while True:
            try:
                start, samples, render_rate = self.render_queue.get_nowait()
            except Empty:
                break
            reference = self._resample(samples, render_rate)
            self.reference.append((start, reference))
        # Храним хвост эха и ограничиваем память при длительном ответе.
        while self.reference and self.reference[0][0] + len(self.reference[0][1]) / self.RATE < timestamp - 1:
            self.reference.popleft()
        near = self._resample(np.frombuffer(block, dtype="<i2").astype(np.float32) / 32768, rate)
        times = timestamp + np.arange(len(near)) / self.RATE
        far = np.zeros(len(near), dtype=np.float32)
        for start, samples in self.reference:
            positions = (times - start) * self.RATE
            mask = (positions >= 0) & (positions < len(samples))
            if np.any(mask):
                far[mask] += np.interp(positions[mask], np.arange(len(samples)), samples)
        clean = self.processor.process(np.ascontiguousarray(near), far)
        return (np.clip(clean, -1, 32767 / 32768) * 32768).astype("<i2").tobytes()

    def close(self) -> None:
        """Освобождает состояние обработки после остановки аудиопотоков."""
        self.processor = None
        self.reference.clear()
        while not self.render_queue.empty():
            self.render_queue.get_nowait()
