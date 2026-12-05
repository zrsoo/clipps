"""faster-whisper wrapper with word timestamps, run in a ProcessPoolExecutor (warm model per process).
On CUDA a single process is used (GPU work serializes; one model in VRAM)."""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)

_MODEL = None
_CFG: tuple | None = None


def _init(model: str, device: str, compute_type: str) -> None:
    global _MODEL, _CFG
    import os

    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    from ..gpu import load_whisper

    _MODEL = load_whisper(model, device, compute_type)
    _CFG = (model, device, compute_type)


def transcribe_file(path: str, ss: float = 0.0, dur: float | None = None, language: str | None = None,
                    vad: bool = True) -> dict:
    """Times are relative to `ss`. Returns {language, segments:[{start,end,text,words:[...]}]}."""
    from ..features.audio import SR, decode_pcm

    if _MODEL is None:
        from ..gpu import pick_asr

        _init(*pick_asr())
    pcm = decode_pcm(Path(path), ss=ss, t=dur)
    audio = pcm.astype("float32") / 32768.0
    if len(audio) < SR // 4:
        return {"language": None, "segments": [], "model": _CFG}
    segs, info = _MODEL.transcribe(audio, word_timestamps=True, vad_filter=vad, language=language,
                                   beam_size=5, condition_on_previous_text=False)
    out = []
    for s in segs:
        words = [{"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word, "prob": round(w.probability, 3)}
                 for w in (s.words or [])]
        out.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip(), "words": words})
    return {"language": info.language, "language_prob": round(info.language_probability, 3), "segments": out,
            "model": _CFG}


class AsrPool:
    def __init__(self, model: str, device: str, compute_type: str, workers: int):
        n = 1 if device == "cuda" else max(1, workers)
        self.desc = f"{model} on {device}/{compute_type} x{n}"
        self.pool = ProcessPoolExecutor(max_workers=n, initializer=_init, initargs=(model, device, compute_type))

    async def transcribe(self, path: Path, ss: float, dur: float, language: str | None = None) -> dict:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.pool, transcribe_file, str(path), ss, dur, language)

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


def all_words(asr: dict) -> list[dict]:
    return [w for s in asr.get("segments", []) for w in s.get("words", [])]


def shift(asr: dict, dt: float) -> dict:
    """Copy with all times shifted by dt."""
    segs = []
    for s in asr.get("segments", []):
        segs.append({**s, "start": s["start"] + dt, "end": s["end"] + dt,
                     "words": [{**w, "start": w["start"] + dt, "end": w["end"] + dt} for w in s.get("words", [])]})
    return {**asr, "segments": segs}
