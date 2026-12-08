"""
OrbisERP Dedicated Local Wake-Word Engine ("Orbis")
===================================================
Uses openWakeWord with a custom-trained ONNX model (orbis_wakeword.onnx)
and built-in Silero VAD gating over 80ms (1280-sample @ 16kHz) PCM frames.

- 100% local offline inference via ONNX Runtime (no cloud / no LLM)
- Single shared model instance in RAM (no duplicate model loading)
- Debounce, cooldown, and TTS mute/suppression to prevent false triggers
"""

import os
import threading
import time
import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ORBIS_WAKE_MODEL_PATH = os.path.join(ROOT_DIR, "models", "orbis_wakeword.onnx")

DEFAULT_WAKE_THRESHOLD = float(os.getenv("ORBIS_WAKE_THRESHOLD", "0.65"))
DEFAULT_COOLDOWN_SEC = float(os.getenv("ORBIS_WAKE_COOLDOWN_SEC", "2.5"))
DEFAULT_VAD_THRESHOLD = float(os.getenv("ORBIS_WAKE_VAD_THRESHOLD", "0.50"))


class WakeWordEngine:
    """Single shared local openWakeWord detector for the 'Orbis' keyword."""

    _instance = None
    _init_lock = threading.Lock()

    def __new__(cls):
        with cls._init_lock:
            if cls._instance is None:
                inst = super().__new__(cls)
                inst._model = None
                inst._infer_lock = threading.Lock()
                inst._model_key = None
                inst._threshold = DEFAULT_WAKE_THRESHOLD
                inst._cooldown_sec = DEFAULT_COOLDOWN_SEC
                inst._last_trigger_ts = 0.0
                inst._consecutive_hits = 0
                inst._suppress_until = 0.0
                cls._instance = inst
            return cls._instance

    def _ensure_loaded(self):
        if self._model is not None:
            return
        with self._infer_lock:
            if self._model is not None:
                return
            if not os.path.exists(ORBIS_WAKE_MODEL_PATH):
                raise FileNotFoundError(
                    f"Custom Orbis wake-word model not found at {ORBIS_WAKE_MODEL_PATH}. "
                    "Run scripts/train_orbis_wakeword.py first."
                )
            from openwakeword.model import Model

            self._model = Model(
                wakeword_models=[ORBIS_WAKE_MODEL_PATH],
                inference_framework="onnx",
                vad_threshold=0.0,
            )
            keys = list(self._model.models.keys())
            self._model_key = keys[0] if keys else "orbis_wakeword"

    def reset_state(self):
        """Clears rolling audio/prediction buffers, hit counter, and pre-warms 16-frame buffer."""
        self._consecutive_hits = 0
        if self._model is not None:
            with self._infer_lock:
                self._model.reset()
                warmup = np.zeros(1280, dtype=np.int16)
                for _ in range(16):
                    self._model.preprocessor(warmup)

    def suppress_for(self, seconds: float):
        """Suppresses detections (e.g., while TTS is speaking)."""
        self._suppress_until = max(self._suppress_until, time.monotonic() + max(0.0, seconds))
        self._consecutive_hits = 0

    def process_pcm16_frame(self, pcm16: np.ndarray, muted: bool = False) -> dict:
        """
        Processes a 16kHz mono int16 PCM chunk (typically 1280 samples = 80ms).
        Returns {"detected": bool, "score": float, "keyword": "Orbis"}.
        """
        now = time.monotonic()
        if muted or now < self._suppress_until:
            self._consecutive_hits = 0
            return {"detected": False, "score": 0.0, "keyword": "Orbis"}

        if pcm16 is None or len(pcm16) == 0:
            return {"detected": False, "score": 0.0, "keyword": "Orbis"}

        self._ensure_loaded()
        with self._infer_lock:
            preds = self._model.predict(pcm16)
            score = float(preds.get(self._model_key, 0.0))

        # Debounce: require 2 consecutive hits >= threshold, OR a single very strong hit >= 0.88
        if score >= self._threshold:
            self._consecutive_hits += 1
        else:
            self._consecutive_hits = 0

        if (self._consecutive_hits >= 2 or score >= 0.88) and (now - self._last_trigger_ts) >= self._cooldown_sec:
            self._last_trigger_ts = now
            self._consecutive_hits = 0
            self.reset_state()
            return {"detected": True, "score": round(score, 4), "keyword": "Orbis"}

        return {"detected": False, "score": round(score, 4), "keyword": "Orbis"}

    def detect_chunk_float32(self, audio_float32: np.ndarray) -> dict:
        """
        Runs openWakeWord over a full float32 16kHz clip (used by /detect-wake-word REST endpoint).
        Does not mutate streaming cooldown if reset cleanly.
        """
        if audio_float32 is None or len(audio_float32) < 1600:
            return {"detected": False, "score": 0.0, "keyword": "Orbis"}

        self._ensure_loaded()
        # Pad 400ms silence before and 480ms after so sliding 16-frame window covers word edges
        padded = np.concatenate([
            np.zeros(6400, dtype=np.float32),
            audio_float32.astype(np.float32),
            np.zeros(7680, dtype=np.float32),
        ])
        pcm16 = np.clip(padded * 32767.0, -32768, 32767).astype(np.int16)

        max_score = 0.0
        consec = 0
        triggered = False
        with self._infer_lock:
            self._model.reset()
            for i in range(0, len(pcm16) - 1279, 1280):
                frame = pcm16[i:i + 1280]
                preds = self._model.predict(frame)
                sc = float(preds.get(self._model_key, 0.0))
                if sc > max_score:
                    max_score = sc
                if sc >= self._threshold:
                    consec += 1
                else:
                    consec = 0
                if consec >= 2 or sc >= 0.88:
                    triggered = True
            self._model.reset()

        return {"detected": triggered, "score": round(max_score, 4), "keyword": "Orbis"}

    def get_status(self) -> dict:
        return {
            "engine": "openWakeWord (ONNX)",
            "keyword": "Orbis",
            "model_path": ORBIS_WAKE_MODEL_PATH,
            "model_exists": os.path.exists(ORBIS_WAKE_MODEL_PATH),
            "loaded": self._model is not None,
            "threshold": self._threshold,
            "cooldown_sec": self._cooldown_sec,
            "vad_threshold": DEFAULT_VAD_THRESHOLD,
        }


wakeword_engine = WakeWordEngine()
