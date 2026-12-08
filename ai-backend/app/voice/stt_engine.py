"""
OrbisERP Voice Pipeline — Speech-to-Text & Wake Word Spotter
============================================================
Runs faster-whisper on local CPU with int8 quantization.
Includes wake-word identification for "Orbis".
"""

import math
import os
import re

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
import numpy as np
from faster_whisper import WhisperModel

# Common wake word trigger patterns for "Orbis"
# NOTE (audit P4): Removed "all\s+this" and "or\s+this" — they matched common English phrases
# and caused frequent false wake-word detections on unrelated speech.
WAKE_PATTERNS = [
    re.compile(r"\b(orbis|orbi|albis|orbiss|aurbis|orvis|or\s+be|orb\s+is)\b", re.IGNORECASE),
    re.compile(r"\b(hey|hi|hello|ok|activate|wake)\s+(orbis|orbi|albis|or\s+be|orb\s+is)\b", re.IGNORECASE),
]

# Common speech-to-text acoustic & phonetic misrecognitions for automotive components
KNOWN_PHONETIC_CORRECTIONS = [
    (re.compile(r"\b(?:shields?\s+classes|shields?\s+glass|shield\s+glass|wind\s+shields?\s+glass|wind\s+shield)\b", re.IGNORECASE), "Windshield Glass"),
    (re.compile(r"\b(?:car\s+bumpers?)\b", re.IGNORECASE), "Car-Bumper"),
    (re.compile(r"\b(?:steering\s+wheels?)\b", re.IGNORECASE), "Steering Wheel"),
    (re.compile(r"\b(?:break\s+assembly)\b", re.IGNORECASE), "Brake Assembly"),
    (re.compile(r"\b(?:side\s+mirrors?)\b", re.IGNORECASE), "Side Mirrors"),
    (re.compile(r"\b(?:rear\s+window\s+glass)\b", re.IGNORECASE), "Rear Window Glass"),
]


def normalize_spoken_transcript(text: str) -> str:
    """Normalizes phonetic variations and acoustic errors in transcribed speech."""
    if not text:
        return ""
    normalized = text
    for pattern, replacement in KNOWN_PHONETIC_CORRECTIONS:
        normalized = pattern.sub(replacement, normalized)
    return normalized


class STTEngine:
    """Lazy-loaded faster-whisper instance optimized for CPU inference."""

    _instance = None
    _model = None

    def __init__(self, model_size: str = "base.en", device: str = "cpu", compute_type: str = "int8"):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type

    def _get_model(self) -> WhisperModel:
        if STTEngine._model is None:
            # Lazy initialize model on CPU with int8 quantization to conserve memory
            STTEngine._model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=4,
                num_workers=1,
            )
        return STTEngine._model

    def transcribe(self, audio_float32: np.ndarray, credential_mode: bool = False, prompt_override: str = None) -> dict:
        """
        Transcribes 16kHz float32 audio to text using faster-whisper.
        """
        if len(audio_float32) == 0:
            return {"text": "", "language": "en", "confidence": 0.0, "segments": []}

        model = self._get_model()
        chosen_prompt = prompt_override if prompt_override is not None else (
            None if credential_mode else (
                "Orbis ERP AI voice assistant for Orbis Car Manufacturing. "
                "Automotive Items: Windshield Glass, Car-Bumper, Steering Wheel, Headlights, Side Mirrors, "
                "Brake Assembly, Battery Pack, Aluminium Sheet, Rear Window Glass, Side Window Glass. "
                "Departments: Manufacturing, Quality, Sales, Purchase, Human Resources, Finance, Accounts, Stores. "
                "Commands: check stock balance, list departments, list suppliers, show purchase orders, stop speaking."
            )
        )
        segments, info = model.transcribe(
            audio_float32,
            beam_size=1,  # Greedy search for fastest CPU response
            language="en",
            vad_filter=False,  # Already filtered by our VAD
            word_timestamps=False,
            initial_prompt=chosen_prompt,
        )

        segments_list = list(segments)
        full_text = " ".join([seg.text.strip() for seg in segments_list]).strip()
        raw_text = full_text
        # Never apply domain-level phonetic autocorrections to emails/passwords
        normalized_text = raw_text if credential_mode else normalize_spoken_transcript(full_text)

        logprobs = [float(getattr(seg, "avg_logprob", -0.35)) for seg in segments_list if getattr(seg, "avg_logprob", None) is not None]
        no_speech_probs = [float(getattr(seg, "no_speech_prob", 0.0)) for seg in segments_list if getattr(seg, "no_speech_prob", None) is not None]
        mean_logprob = (sum(logprobs) / len(logprobs)) if logprobs else -1.5
        max_no_speech_prob = max(no_speech_probs) if no_speech_probs else 0.0
        confidence = round(float(math.exp(max(-4.0, min(0.0, mean_logprob)))), 4) if full_text else 0.0

        # Check wake word presence
        has_wake_word = self.has_wake_word(normalized_text)

        # Strip wake-word prefix from query so "Orbis check stock" becomes "check stock"
        clean_text = self.strip_wake_word(normalized_text)

        return {
            "text": normalized_text,
            "raw_text": raw_text,
            "clean_query": clean_text,
            "has_wake_word": has_wake_word,
            "confidence": confidence,
            "no_speech_prob": round(max_no_speech_prob, 4),
            "language": info.language,
            "duration": info.duration,
        }

    @staticmethod
    def has_wake_word(text: str) -> bool:
        """Determines if the transcript contains the wake word 'Orbis'."""
        if not text:
            return False
        return any(p.search(text) for p in WAKE_PATTERNS)

    @staticmethod
    def strip_wake_word(text: str) -> str:
        """Removes the wake word from the query for clean intent routing."""
        if not text:
            return ""
        # Remove patterns like "Hey Orbis", "Orbis", "or be", "orb is" from beginning
        # NOTE (audit P4): Removed "or\s+this" and "all\s+this" to match WAKE_PATTERNS cleanup.
        cleaned = re.sub(
            r"^(hey|hi|hello|ok|activate)?\s*(orbis|orbi|albis|orbiss|or\s+be|orb\s+is)[,\s]*",
            "",
            text,
            flags=re.IGNORECASE,
        )
        # Normalize phonetic artifacts from fast speech e.g. "checked store levels" -> "check store levels"
        cleaned = re.sub(r"^checked\s+", "check ", cleaned, flags=re.IGNORECASE)
        return cleaned.strip()

