"""Проверки отмены озвучки и безопасного подключения эхоподавления."""

import importlib.util
from pathlib import Path
from queue import Queue
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

import barge_in
from barge_in import EchoCancellation, ReplyTask

spec = importlib.util.spec_from_file_location("speaker_rasp", Path(__file__).with_name("speaker-rasp.py"))
speaker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(speaker)


class BargeInTests(unittest.TestCase):
    def test_cancel_closes_only_its_response(self):
        task, other = ReplyTask(), ReplyTask()
        closed = threading.Event()
        task.response = Mock(close=closed.set)
        task.cancel()
        self.assertTrue(closed.wait(1))
        self.assertTrue(task.cancelled.is_set())
        self.assertFalse(other.cancelled.is_set())

    def test_cancel_exits_empty_pcm_buffer(self):
        task = ReplyTask()
        with patch.object(speaker.sd, "OutputStream") as output:
            worker = threading.Thread(target=speaker.speak_pcm, args=(Queue(), 24000, None, task))
            worker.start()
            task.cancel()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            output.assert_not_called()

    def test_cancel_discards_late_audio(self):
        task = ReplyTask()
        task.cancel()
        response = Mock()
        response.iter_lines.return_value = [b'{"type":"audio_chunk","wav":"AAAA"}']
        audio = Mock()
        speaker._read_chat_stream(response, None, audio, task)
        audio.assert_not_called()

    def test_cancel_aborts_active_pcm_playback(self):
        task = ReplyTask()
        packets = Queue()
        packets.put(bytes(6000 * 2))
        stream = Mock()
        def open_stream(**kwargs):
            task.cancel()
            with self.assertRaises(speaker.sd.CallbackAbort):
                kwargs["callback"](np.zeros((480, 1), dtype="int16"), 480, Mock(), None)
            return stream
        context = Mock()
        context.__enter__ = Mock(return_value=stream)
        context.__exit__ = Mock(return_value=False)
        def factory(**kwargs):
            open_stream(**kwargs)
            return context
        with patch.object(speaker.sd, "OutputStream", side_effect=factory):
            speaker.speak_pcm(packets, 24000, None, task)
        stream.abort.assert_called_once()

    def test_wake_during_reply_cancels_and_starts_command_capture(self):
        task = ReplyTask()
        context = Mock()
        context.__enter__ = Mock(return_value=Mock())
        def input_stream(**kwargs):
            kwargs["callback"](bytes(3200), 1600,
                               Mock(inputBufferAdcTime=0.0, currentTime=0.0), False)
            return context
        context.__exit__ = Mock(return_value=False)
        detector = Mock()
        detector.accept.return_value = ("джарвис", False, True)
        speaker.stop_event.clear()
        speaker.is_busy.set()
        try:
            with patch.object(speaker.echo_cancellation, "enable", return_value=True), patch.object(speaker, "active_reply", task), patch.object(speaker, "MODEL_PATH") as path, patch.object(speaker, "Model"), patch.object(speaker, "WakeDetector", return_value=detector), patch.object(speaker.sd, "query_devices", return_value={"default_samplerate": 16000, "name": "AEC"}), patch.object(speaker.sd, "RawInputStream", side_effect=input_stream), patch.object(speaker.sd, "stop"), patch.object(speaker, "visualizer"), patch.object(speaker, "screen_glow", side_effect=lambda enabled: speaker.stop_event.set()):
                path.exists.return_value = True
                speaker.listen()
            self.assertTrue(task.cancelled.is_set())
            self.assertFalse(speaker.is_busy.is_set())
            detector.accept.assert_called_once()
        finally:
            speaker.stop_event.clear()
            speaker.is_busy.clear()

    def test_cancelled_worker_does_not_reset_new_visual_state(self):
        task = ReplyTask()
        task.cancel()
        with patch.object(speaker, "visualizer") as visual, patch.object(speaker, "active_reply", task):
            speaker.cook("Старый вопрос", task=task)
            visual.set_listening.assert_not_called()
            visual.set_waiting.assert_not_called()

    def test_aec_uses_render_timestamps_and_resamples_stereo(self):
        echo = EchoCancellation()
        echo.processor = Mock(process=lambda near, far: near)
        captured = {}
        def process(near, far):
            captured["near"], captured["far"] = near.copy(), far.copy()
            return near
        echo.processor.process = process
        stereo = np.full((4800, 2), 8192, dtype="int16")
        echo.render(stereo, 48000, 10.1)
        clean = echo.process(bytes(4800 * 2), 48000, 10.0)
        self.assertEqual(len(clean), 1600 * 2)
        self.assertEqual(float(np.max(captured["far"])), 0)
        echo.process(bytes(4800 * 2), 48000, 10.1)
        self.assertAlmostEqual(float(np.mean(captured["far"][20:-20])), .25, places=3)

    def test_aec_missing_dependency_disables_barge_in(self):
        import sys
        with patch.dict(sys.modules, {"pywebrtc_audio": None}):
            echo = EchoCancellation()
            self.assertFalse(echo.enable())
            self.assertIsNone(echo.processor)

    def test_aec_native_echo_attenuation_and_reference_retention(self):
        from scipy.signal import lfilter
        rng = np.random.default_rng(42)
        far = lfilter([1], [1, -.8], rng.normal(0, .1, 16000 * 5)).astype("float32")
        mic = np.pad(far[:-800], (800, 0)) * .5
        echo = EchoCancellation()
        self.assertTrue(echo.enable())
        cleaned = []
        for i in range(0, len(far), 1600):
            echo.render(far[i:i + 1600], 16000, i / 16000)
            packet = (mic[i:i + 1600] * 32768).astype("<i2").tobytes()
            cleaned.append(np.frombuffer(echo.process(packet, 16000, i / 16000), dtype="<i2"))
        output = np.concatenate(cleaned).astype("float32") / 32768
        self.assertLess(float(np.mean(output[32000:] ** 2)), float(np.mean(mic[32000:] ** 2)) / 100)
        self.assertLess(len(echo.reference), 15)
        echo.close()
        self.assertEqual(len(echo.reference), 0)

    def test_aec_preserves_independent_voice_over_echo(self):
        from scipy.signal import correlate, lfilter
        rng = np.random.default_rng(42)
        rate = 16000
        times = np.arange(rate * 6) / rate
        far = lfilter([1], [1, -.8], rng.normal(0, .1, len(times))).astype("float32")
        # Независимый гармонический сигнал с паузами имитирует голос поверх эха.
        user = (.2 * np.sin(2 * np.pi * (170 * times + 2 * times ** 2))
                + .1 * np.sin(2 * np.pi * (340 * times + 4 * times ** 2)))
        user *= np.maximum(0, np.sin(2 * np.pi * 3 * times))
        user[:rate * 3] = 0
        mic = .4 * np.pad(far[:-640], (640, 0)) + user
        echo = EchoCancellation()
        self.assertTrue(echo.enable())
        cleaned = []
        for i in range(0, len(times), 1600):
            echo.render(far[i:i + 1600], rate, i / rate)
            packet = (mic[i:i + 1600] * 32768).astype("<i2").tobytes()
            cleaned.append(np.frombuffer(echo.process(packet, rate, i / rate), dtype="<i2"))
        output = np.concatenate(cleaned).astype("float32")[4 * rate:] / 32768
        user = user[4 * rate:]
        # Учитываем внутреннюю задержку AEC при сравнении с исходным голосом.
        correlation = np.max(correlate(output, user, method="fft"))
        correlation /= np.sqrt(np.sum(output ** 2) * np.sum(user ** 2))
        self.assertGreater(float(correlation), .75)
        self.assertGreater(float(np.mean(output ** 2)), float(np.mean(user ** 2)) * .4)


if __name__ == "__main__":
    unittest.main()
