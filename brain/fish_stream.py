"""Двунаправленный поток текста и PCM через Fish Audio."""

import os
from threading import Event, Thread
from queue import Empty
from voice_load_2 import FISH_JARVIS_VOICE_ID

RATE = 24000


def stream_pcm(phrases, on_pcm):
    """Отправляет фразы в одну сессию и передаёт PCM по мере поступления."""
    import msgpack
    from websockets.sync.client import connect

    stopped = Event()
    headers = {
        "Authorization": "Bearer " + os.environ["FISH_API_KEY"].strip(),
        "model": os.getenv("FISH_TTS_MODEL", "s3-pro-free"),
    }
    with connect("wss://api.fish.audio/v1/tts/live", additional_headers=headers,
                 open_timeout=4, close_timeout=1) as socket:
        def send(event):
            socket.send(msgpack.packb(event, use_bin_type=True))

        def send_phrases():
            try:
                first = True
                while not stopped.is_set():
                    try:
                        phrase = phrases.get(timeout=0.25)
                    except Empty:
                        continue
                    if phrase is None:
                        send({"event": "stop"})
                        return
                    send({"event": "text", "text": phrase + " "})
                    if first:
                        send({"event": "flush"})
                        first = False
            except Exception:
                socket.close()

        send({"event": "start", "request": {
            "text": "",
            "reference_id": os.getenv("FISH_VOICE_ID", FISH_JARVIS_VOICE_ID),
            "format": "pcm", "sample_rate": RATE, "latency": "balanced",
            "min_chunk_length": 25, "condition_on_previous_chunks": True,
        }})
        sender = Thread(target=send_phrases, daemon=True)
        sender.start()
        try:
            while True:
                event = msgpack.unpackb(socket.recv(timeout=15), raw=False)
                kind = event["event"]
                if kind == "audio" and event.get("audio"):
                    on_pcm(event["audio"])
                elif kind == "finish" and event.get("reason") == "stop":
                    break
                elif kind in ("error", "finish"):
                    raise RuntimeError("Fish Audio не завершил синтез")
        finally:
            stopped.set()
            socket.close()
            sender.join(timeout=1)
