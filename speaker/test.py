import sys
import wave
import json
from pathlib import Path
from vosk import KaldiRecognizer, Model

BASE_DIR = Path(__file__).resolve().parent
model = Model(str(BASE_DIR.parent / "models" / "vosk" / "vosk-model-small-ru-0.22"))

WAV_FILE = BASE_DIR / "audio" / "response_2.wav"

wf = wave.open(str(WAV_FILE), "rb")
rec = KaldiRecognizer(model, 16000)

while True:
    data = wf.readframes(4000)
    if len(data) == 0:
        break
    if rec.AcceptWaveform(data):
        text = json.loads(rec.Result())["text"]
        if text: print(text)

print(json.loads(rec.FinalResult())["text"])