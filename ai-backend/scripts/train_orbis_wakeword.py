"""
Train and export a custom local openWakeWord ONNX model specifically for "Orbis".

Pipeline:
1. Synthesizes diverse multi-speaker positive samples ("Orbis", "Hey Orbis") and
   hard-negative samples (similar words like "orbit", "office", "all this", "or this",
   "order", plus ERP phrases) using Edge-TTS, decoded via PyAV to 16kHz mono PCM.
2. Applies acoustic augmentations (volume scaling for distance/loudness, speed shifts,
   random temporal alignment, fan/room hum, keyboard clicks, and white noise).
3. Extracts 96-dim openWakeWord speech embeddings via AudioFeatures (melspectrogram.onnx
   + embedding_model.onnx) over sliding 16-frame (1.28s) windows.
4. Trains a lightweight PyTorch MLP classifier on CPU and exports it to:
   e:\\Orbis\\ai-backend\\models\\orbis_wakeword.onnx
   matching openWakeWord's [1, 16, 96] -> [1, 1] ONNX contract.
"""

import asyncio
import io
import os
import random
import sys
import numpy as np
import av
import edge_tts
import torch
import torch.nn as nn
import torchaudio
from openwakeword.utils import AudioFeatures

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_OUT_PATH = os.path.join(ROOT_DIR, "models", "orbis_wakeword.onnx")

VOICES = [
    "en-US-JennyNeural",
    "en-US-GuyNeural",
    "en-US-AriaNeural",
    "en-GB-SoniaNeural",
    "en-GB-RyanNeural",
    "en-AU-NatashaNeural",
    "en-IN-NeerjaNeural",
    "en-IN-PrabhatNeural",
]

POSITIVE_PHRASES = [
    "Orbis",
    "Orbis.",
    "Hey Orbis",
    "Orbis, hello",
]

HARD_NEGATIVE_PHRASES = [
    "orbit",
    "orbits",
    "orbiter",
    "office",
    "order",
    "all this",
    "or this",
    "for this",
    "service",
    "canvas",
    "always",
    "bonus",
    "focus",
    "notice",
    "corpus",
    "aurora",
    "check stock levels",
    "open purchase orders",
    "good morning",
    "thank you very much",
    "please save the document",
    "what time is it",
    "show inventory balance",
]


def decode_mp3_to_16k_float(mp3_bytes: bytes) -> np.ndarray:
    resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
    chunks = []
    with av.open(io.BytesIO(mp3_bytes), format="mp3") as container:
        for frame in container.decode(audio=0):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        for rf in resampler.resample(None):
            chunks.append(rf.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    audio = np.concatenate(chunks).astype(np.float32)
    # Trim leading/trailing near-silence
    nz = np.where(np.abs(audio) > 0.01)[0]
    if len(nz) > 0:
        pad = 1600
        s = max(0, int(nz[0]) - pad)
        e = min(len(audio), int(nz[-1]) + pad)
        audio = audio[s:e]
    return audio


async def synth_clips(phrases, voices) -> list[np.ndarray]:
    clips = []
    sem = asyncio.Semaphore(6)

    async def one(phrase, voice):
        async with sem:
            comm = edge_tts.Communicate(phrase, voice)
            buf = io.BytesIO()
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.write(chunk["data"])
            arr = decode_mp3_to_16k_float(buf.getvalue())
            if len(arr) >= 3200:
                clips.append(arr)

    tasks = [one(p, v) for p in phrases for v in voices]
    await asyncio.gather(*tasks)
    return clips


def speed_perturb(arr: np.ndarray, factor: float) -> np.ndarray:
    if abs(factor - 1.0) < 1e-3:
        return arr
    t = torch.from_numpy(arr).unsqueeze(0)
    fake_sr = int(16000 * factor)
    res = torchaudio.functional.resample(t, orig_freq=fake_sr, new_freq=16000)
    return res.squeeze(0).numpy().astype(np.float32)


def embed_clip_windows(fe: AudioFeatures, audio_f32: np.ndarray, lead_samples: int = 8960, trail_samples: int = 6400) -> list[np.ndarray]:
    """
    Streams 1280-sample (80ms) chunks through AudioFeatures (identical to live Model.predict)
    and returns the list of (1, 16, 96) windows captured after each step once warm.
    """
    padded = np.concatenate([
        np.zeros(lead_samples, dtype=np.float32),
        audio_f32,
        np.zeros(trail_samples, dtype=np.float32),
    ])
    rem = len(padded) % 1280
    if rem:
        padded = np.concatenate([padded, np.zeros(1280 - rem, dtype=np.float32)])
    pcm16 = np.clip(padded * 32767.0, -32768, 32767).astype(np.int16)

    fe.reset()
    windows = []
    # Feed enough initial silence so feature_buffer has >= 16 frames
    warmup = np.zeros(1280, dtype=np.int16)
    for _ in range(16):
        fe(warmup)
    for i in range(0, len(pcm16), 1280):
        fe(pcm16[i:i + 1280])
        windows.append(fe.get_features(16)[0].copy())
    return windows


def build_positive_windows(fe: AudioFeatures, clips: list[np.ndarray]) -> np.ndarray:
    pos_windows = []
    for clip in clips:
        for speed in (0.94, 1.0, 1.06):
            sp_clip = speed_perturb(clip, speed)
            for gain in (0.25, 0.55, 0.9, 1.15):
                scaled = np.clip(sp_clip * gain, -0.98, 0.98)
                if random.random() < 0.5:
                    noise_lvl = random.uniform(0.002, 0.015)
                    scaled = np.clip(scaled + np.random.randn(len(scaled)).astype(np.float32) * noise_lvl, -0.98, 0.98)
                # Word ends right before trail_samples (6400 = 5 frames), so peak detection frames are the last 6 windows
                wins = embed_clip_windows(fe, scaled, lead_samples=8960, trail_samples=5120)
                if len(wins) < 6:
                    continue
                for w in wins[-6:-1]:
                    pos_windows.append(w)
    return np.stack(pos_windows, axis=0).astype(np.float32)


def build_negative_windows(fe: AudioFeatures, neg_clips: list[np.ndarray]) -> np.ndarray:
    neg_windows = []
    for i, clip in enumerate(neg_clips):
        speeds = (0.94, 1.0, 1.06) if i < 64 else (1.0,)
        for speed in speeds:
            sp_clip = speed_perturb(clip, speed)
            for gain in (0.35, 0.75, 1.1):
                scaled = np.clip(sp_clip * gain, -0.98, 0.98)
                wins = embed_clip_windows(fe, scaled, lead_samples=6400, trail_samples=14080)
                for w in wins:
                    neg_windows.append(w)

    sr = 16000
    for _ in range(15):
        dur = sr * 2
        n1 = np.random.randn(dur).astype(np.float32) * random.uniform(0.0005, 0.025)
        t = np.arange(dur, dtype=np.float32) / sr
        hum = (0.04 * np.sin(2 * np.pi * random.uniform(50, 140) * t) + n1).astype(np.float32)
        clicks = np.random.randn(dur).astype(np.float32) * 0.002
        for _k in range(6):
            pos = random.randint(0, dur - 200)
            clicks[pos:pos + 120] += np.random.randn(120).astype(np.float32) * 0.35
        for arr in (n1, hum, clicks):
            wins = embed_clip_windows(fe, arr, lead_samples=0, trail_samples=0)
            for idx in range(0, len(wins), 3):
                neg_windows.append(wins[idx])

    return np.stack(neg_windows, axis=0).astype(np.float32)


class OrbisWakeClassifier(nn.Module):
    def __init__(self):
        super().__init__()
        self.net = nn.Sequential(
            nn.Flatten(),
            nn.Linear(16 * 96, 128),
            nn.ReLU(),
            nn.Dropout(0.25),
            nn.Linear(128, 32),
            nn.ReLU(),
            nn.Linear(32, 1),
            nn.Sigmoid(),
        )

    def forward(self, x):
        return self.net(x)


def main():
    random.seed(42)
    np.random.seed(42)
    torch.manual_seed(42)

    print("1. Synthesizing positive & hard-negative speech clips via Edge-TTS...")
    pos_clips = asyncio.run(synth_clips(POSITIVE_PHRASES, VOICES))
    neg_clips = asyncio.run(synth_clips(HARD_NEGATIVE_PHRASES[:8], VOICES)) + asyncio.run(synth_clips(HARD_NEGATIVE_PHRASES[8:], VOICES[:2]))
    print(f"   pos_clips={len(pos_clips)}, neg_clips={len(neg_clips)}")

    print("2. Extracting openWakeWord 96-dim speech embeddings...")
    fe = AudioFeatures(inference_framework="onnx")
    X_pos = build_positive_windows(fe, pos_clips)
    X_neg = build_negative_windows(fe, neg_clips)
    print(f"   X_pos={X_pos.shape}, X_neg={X_neg.shape}")

    X = np.concatenate([X_pos, X_neg], axis=0)
    y = np.concatenate([
        np.ones((len(X_pos), 1), dtype=np.float32),
        np.zeros((len(X_neg), 1), dtype=np.float32),
    ], axis=0)

    perm = np.random.permutation(len(X))
    X, y = X[perm], y[perm]

    split = int(0.85 * len(X))
    X_tr, y_tr = torch.from_numpy(X[:split]), torch.from_numpy(y[:split])
    X_va, y_va = torch.from_numpy(X[split:]), torch.from_numpy(y[split:])

    print("3. Training OrbisWakeClassifier...")
    model = OrbisWakeClassifier()
    pos_weight = 1.0
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-3)
    loss_fn = nn.BCELoss(reduction="none")

    batch_size = 64
    for epoch in range(28):
        model.train()
        idx = torch.randperm(len(X_tr))
        for i in range(0, len(X_tr), batch_size):
            b = idx[i:i + batch_size]
            xb, yb = X_tr[b], y_tr[b]
            preds = model(xb).clamp(1e-6, 1.0 - 1e-6)
            weights = torch.where(yb > 0.5, pos_weight, 1.0)
            loss = (loss_fn(preds, yb) * weights).mean()
            opt.zero_grad()
            loss.backward()
            opt.step()

    model.eval()
    with torch.no_grad():
        va_preds = model(X_va)
        pos_mask = y_va > 0.5
        neg_mask = y_va < 0.5
        tpr = float((va_preds[pos_mask] >= 0.5).float().mean().item()) if pos_mask.any() else 0.0
        fpr = float((va_preds[neg_mask] >= 0.5).float().mean().item()) if neg_mask.any() else 0.0
        print(f"   Validation TPR (@0.50)={tpr:.4f}, FPR (@0.50)={fpr:.4f}")

    os.makedirs(os.path.dirname(MODEL_OUT_PATH), exist_ok=True)
    dummy = torch.zeros(1, 16, 96, dtype=torch.float32)
    try:
        torch.onnx.export(
            model,
            dummy,
            MODEL_OUT_PATH,
            input_names=["input"],
            output_names=["output"],
            opset_version=13,
            do_constant_folding=True,
            dynamo=False,
        )
    except Exception:
        # Pure onnx.helper fallback (zero torch dynamo/onnxscript dependency)
        import onnx
        from onnx import helper, TensorProto, numpy_helper

        sd = {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}
        nodes = [
            helper.make_node("Flatten", ["input"], ["flat"], axis=1),
            helper.make_node("Gemm", ["flat", "w1", "b1"], ["h1"], transB=1),
            helper.make_node("Relu", ["h1"], ["a1"]),
            helper.make_node("Gemm", ["a1", "w2", "b2"], ["h2"], transB=1),
            helper.make_node("Relu", ["h2"], ["a2"]),
            helper.make_node("Gemm", ["a2", "w3", "b3"], ["logits"], transB=1),
            helper.make_node("Sigmoid", ["logits"], ["output"]),
        ]
        inits = [
            numpy_helper.from_array(sd["net.1.weight"], name="w1"),
            numpy_helper.from_array(sd["net.1.bias"], name="b1"),
            numpy_helper.from_array(sd["net.4.weight"], name="w2"),
            numpy_helper.from_array(sd["net.4.bias"], name="b2"),
            numpy_helper.from_array(sd["net.6.weight"], name="w3"),
            numpy_helper.from_array(sd["net.6.bias"], name="b3"),
        ]
        graph = helper.make_graph(
            nodes,
            "OrbisWakeWord",
            [helper.make_tensor_value_info("input", TensorProto.FLOAT, [1, 16, 96])],
            [helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 1])],
            initializer=inits,
        )
        onnx_model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
        onnx_model.ir_version = 8
        onnx.checker.check_model(onnx_model)
        onnx.save(onnx_model, MODEL_OUT_PATH)

    print(f"4. Exported custom ONNX model to {MODEL_OUT_PATH} ({os.path.getsize(MODEL_OUT_PATH)} bytes)")
    from openwakeword.model import Model as OWWModel
    oww = OWWModel(wakeword_models=[MODEL_OUT_PATH], inference_framework="onnx")
    print("5. Verified openWakeWord Model load keys:", list(oww.models.keys()))


if __name__ == "__main__":
    main()
