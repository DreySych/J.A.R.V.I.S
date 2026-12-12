import sounddevice as sd
import soundfile as sf
import numpy as np
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
AUDIO_DIR = BASE_DIR / "audio"
AUDIO_DIR.mkdir(exist_ok=True)
FILE_PATH = AUDIO_DIR / "response_2.wav"

# Получаем частоту дискретизации твоего микрофона по умолчанию
device_info = sd.query_devices(kind='input')
fs_default = int(device_info['default_samplerate'])
DURATION = 5  # секунд записи

print(f"Микрофон: {device_info['name']}")
print(f"Запись {DURATION} секунд (частота {fs_default} Гц)... Говори!")

# Записываем звук с микрофона
recording = sd.rec(int(DURATION * fs_default), samplerate=fs_default, channels=1, dtype='float32')
sd.wait()  # Ждем, пока запись закончится

print("Запись окончена! Конвертирую в 16 кГц для Vosk...")

# Делаем массив плоским (на всякий случай)
recording = recording.flatten()

# Пересчитываем частоту до 16000 Гц
target_fs = 16000
if fs_default != target_fs:
    duration = len(recording) / fs_default
    x_old = np.linspace(0, duration, len(recording))
    x_new = np.linspace(0, duration, int(len(recording) * target_fs / fs_default))
    recording = np.interp(x_new, x_old, recording)

# Конвертируем в 16-битный формат PCM и сохраняем
recording_int16 = np.clip(recording * 32767, -32768, 32767).astype(np.int16)
sf.write(str(FILE_PATH), recording_int16, target_fs)

print(f"Файл сохранен: {FILE_PATH}")