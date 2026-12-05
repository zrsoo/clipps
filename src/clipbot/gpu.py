"""CUDA runtime wiring for CTranslate2 (faster-whisper) and ASR model selection."""
from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)
_dll_handles: list = []


def setup_cuda_dlls() -> list[str]:
    """On Windows, expose cuBLAS/cuDNN DLLs from the nvidia-* wheels to CTranslate2."""
    added: list[str] = []
    if sys.platform != "win32":
        return added
    try:
        import nvidia  # namespace package from nvidia-cublas-cu12 / nvidia-cudnn-cu12
    except ImportError:
        return added
    for root in list(getattr(nvidia, "__path__", [])):
        for bindir in Path(root).glob("*/bin"):
            if any(bindir.glob("*.dll")):
                s = str(bindir)
                if s not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
                try:
                    _dll_handles.append(os.add_dll_directory(s))
                except OSError:
                    pass
                added.append(s)
    return added


@lru_cache(maxsize=1)
def cuda_device_count() -> int:
    setup_cuda_dlls()
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count()
    except Exception:
        return 0


def pick_asr(model: str = "auto", device: str = "auto", compute_type: str = "auto") -> tuple[str, str, str]:
    """(model, device, compute_type). auto: large-v3-turbo/float16 on CUDA, small/int8 on CPU."""
    if device == "auto":
        device = "cuda" if cuda_device_count() > 0 else "cpu"
    if model == "auto":
        # language is auto-detected, so CPU uses the multilingual `small`
        model = "large-v3-turbo" if device == "cuda" else "small"
    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"
    return model, device, compute_type


_models: dict[tuple[str, str, str], object] = {}


def load_whisper(model: str, device: str, compute_type: str):
    """Cached WhisperModel; falls back to CPU if the CUDA runtime is unusable."""
    from faster_whisper import WhisperModel

    key = (model, device, compute_type)
    if key in _models:
        return _models[key]
    setup_cuda_dlls()
    try:
        m = WhisperModel(model, device=device, compute_type=compute_type)
    except Exception as e:  # missing cuDNN etc.
        if device != "cuda":
            raise
        log.warning("CUDA whisper load failed (%s); falling back to CPU small/int8", e)
        model, device, compute_type = pick_asr("auto", "cpu", "auto")
        m = WhisperModel(model, device=device, compute_type=compute_type)
        key = (model, device, compute_type)
    _models[key] = m
    return m
