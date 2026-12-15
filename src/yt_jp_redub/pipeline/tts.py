"""TTS backends. IndexTTS-2.5 runs as a subprocess in its own environment."""

from __future__ import annotations

import itertools
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from .pace import max_speech_sec

log = logging.getLogger(__name__)
WORKER = Path(__file__).resolve().parents[1] / "tts_worker" / "indextts_server.py"
MEL_TOKENS_PER_SEC = 50  # IndexTTS-2.5's speech tokens: 1.72 mel frames each at 22050 Hz / 256


def _venv_python(project: Path) -> Path:
    win = project / ".venv" / "Scripts" / "python.exe"
    return win if win.exists() else project / ".venv" / "bin" / "python"


def _limits(cfg) -> tuple[float, float]:
    """The shortest and longest a take may be made, as factors of its natural length."""
    return 1.0 / cfg.max_speedup, cfg.max_slowdown


class IndexTTSClient:
    def __init__(self, indextts_dir: Path, cfg):
        self.cfg = cfg  # the [tts] settings, read at every take: the settings dialog changes the speeds
        py = _venv_python(indextts_dir)
        if not py.exists():
            raise RuntimeError(f"IndexTTS environment not found at {indextts_dir} (run setup).")
        if not (indextts_dir / "checkpoints" / "gpt.pth").exists():
            raise RuntimeError(f"IndexTTS-2.5 weights missing in {indextts_dir / 'checkpoints'} (run setup).")
        cmd = [str(py), str(WORKER), "--model-dir", "checkpoints"] + (["--bf16"] if cfg.use_bf16 else [])
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        env.pop("VIRTUAL_ENV", None)
        # the worker's own output; kept open for the process's lifetime, closed in close()
        self._stderr_log = open(  # noqa: SIM115
            indextts_dir.parent / "indextts_worker.log", "a", encoding="utf-8", errors="replace"
        )
        log.info("Starting IndexTTS worker")
        self.proc = subprocess.Popen(
            cmd,
            cwd=indextts_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_log,
            text=True,
            encoding="utf-8",
            env=env,
            bufsize=1,
        )
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        try:
            ready = self._read()
            if not ready.get("ready"):
                raise RuntimeError(f"IndexTTS worker failed to start: {ready}")
        except Exception:
            self.close()
            raise
        log.info("IndexTTS ready on %s", ready.get("device"))

    def _read(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(
                f"IndexTTS worker exited (code {self.proc.poll()}); see third_party/indextts_worker.log"
            )
        return json.loads(line)

    def synth(self, text: str, ref: Path, out: Path, min_sec: float, max_sec: float) -> float:
        """Voices text into out, lasting min_sec to max_sec (max_sec wins if they cross): at its natural
        pace when that lands in between, else sped up or slowed just enough, within the speed limits.
        The worker picks the pace once it knows the take's natural length; returns it as a factor of
        that length."""
        lo, hi = _limits(self.cfg)
        req = {
            "id": next(self._ids),
            "text": text,
            "ref": str(ref.resolve()),
            "out": str(out.resolve()),
            "lang": self.cfg.lang,
            "min_sec": round(min_sec, 3),
            "max_sec": round(max_sec, 3),
            "min_factor": round(lo, 3),
            "max_factor": round(hi, 3),
            "max_mel_tokens": int(MEL_TOKENS_PER_SEC * max_speech_sec(text)),
            "emo_alpha": self.cfg.emo_alpha,
            "num_beams": self.cfg.num_beams,
        }
        with self._lock:
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            rep = self._read()
        if not rep.get("ok"):
            raise RuntimeError(f"IndexTTS: {rep.get('error')}")
        return rep["factor"]

    def close(self) -> None:
        try:
            self.proc.stdin.write('{"cmd":"quit"}\n')
            self.proc.stdin.flush()
            self.proc.wait(10)
        except Exception:
            self.proc.kill()
            self.proc.wait()
        finally:
            self._stderr_log.close()


class MockTTS:
    """Speech-like placeholder audio (~0.14 s per character), for testing without a GPU."""

    def __init__(self, cfg):
        self.cfg = cfg

    def synth(self, text: str, ref: Path, out: Path, min_sec: float, max_sec: float) -> float:
        from .ff import write_wav

        time.sleep(float(os.environ.get("YTJP_MOCK_TTS_DELAY", "0")))  # simulate a slow GPU in tests
        sr = 22050
        natural = max(0.3, 0.14 * len(text))
        factor = float(np.clip(min(max(natural, min_sec), max_sec) / natural, *_limits(self.cfg)))
        dur = natural * factor
        t = np.arange(int(sr * dur)) / sr
        f0 = 140 + 30 * np.sin(2 * np.pi * 0.7 * t)
        env = 0.5 * (1 + np.sin(2 * np.pi * 4.5 * t)) * np.minimum(1, np.minimum(t, dur - t) * 20)
        wav = 0.2 * env * np.sin(2 * np.pi * np.cumsum(f0) / sr)
        write_wav(out, wav.astype(np.float32)[:, None], sr)
        return factor

    def close(self) -> None:
        pass


def make_tts(cfg):
    if cfg.tts.backend == "mock":
        return MockTTS(cfg.tts)
    return IndexTTSClient(cfg.indextts_dir, cfg.tts)
