"""WhisperX transcription (run through its CLI so progress can be streamed into the job)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

PROGRESS_RE = re.compile(r"Progress:\s*([0-9]+(?:\.[0-9]+)?)%")
# tqdm bars (model downloads):  " 68%|######8   | 244M/360M [00:12<00:05, 21.9MB/s]"
TQDM_RE = re.compile(r"^\s*(\d{1,3})%\|.*?\|\s*([0-9.]+\s*[A-Za-z]*)/([0-9.]+\s*[A-Za-z]*)")

# Share of the transcribe stage given to each phase: (load end, transcription end, alignment end).
PHASES = (0.05, 0.85, 1.0)

# WhisperX 3.8's default speaker model. It is "gated": the Hugging Face account behind HF_TOKEN must accept
# its conditions once on the model's page before the token can download it.
DEFAULT_DIARIZE_MODEL = "pyannote/speaker-diarization-community-1"


def _mmss(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"
    return f"{seconds // 60}m {seconds % 60:02d}s"


class _Tracker:
    """Turns WhisperX output into stage progress with a message, ETA, and an elapsed-time heartbeat.

    Phases: load (model download/load, voice detection; no real progress available)
    -> transcribe ("Progress: x%" lines) -> align (a second "Progress: x%" run).
    Speaker guessing is a separate step (diarize() below).
    """

    def __init__(self, progress: Callable[[float, str], None]):
        self._progress = progress
        self.load_end, self.trans_end, self.align_end = PHASES
        self._lock = threading.Lock()
        self.phase = "load"
        self.phase_started = time.time()
        self.frac = 0.0
        self.base_msg = "Loading the model"
        self.detail = ""
        self.last_pct = -1.0
        self.first_pct: tuple[float, float] | None = None  # (time, pct) of the first progress line in this phase
        self._dl_bucket: dict[str, int] = {}
        self._last_emit = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._emit()
        self._thread.start()

    # -- output parsing
    def whisper_progress(self, pct: float) -> None:
        with self._lock:
            if self.phase in ("load", "speech"):
                self._enter("transcribe", "Transcribing audio")
            elif self.phase in ("transcribe", "align_load") and (self.phase == "align_load" or pct < self.last_pct - 50 or self.last_pct >= 99.99):
                self._enter("align", "Aligning words")
            self.last_pct = pct
            now = time.time()
            if self.first_pct is None:
                self.first_pct = (now, pct)
            if self.phase == "transcribe":
                self.frac = self.load_end + (self.trans_end - self.load_end) * pct / 100
            else:
                self.frac = self.trans_end + (self.align_end - self.trans_end) * pct / 100
            self.detail = f"{pct:.0f}%"
            t0, p0 = self.first_pct
            if pct - p0 >= 2 and now - t0 >= 20:
                left = (now - t0) * (100 - pct) / (pct - p0)
                self.detail += f", about {_mmss(left)} left"
            self._emit()

    def download(self, pct: int, done: str, total: str) -> str | None:
        """Model download bar: show it in the message; log only every 25%."""
        with self._lock:
            self.detail = f"downloading model files (first run only): {pct}% of {total}"
            self._emit()
            bucket = 100 if pct >= 100 else pct // 25 * 25
            if self._dl_bucket.get(total) == bucket:
                return None
            self._dl_bucket[total] = bucket
            return f"Downloading model files: {pct}% of {total}"

    def hint(self, line: str) -> None:
        """React to WhisperX's own log lines (needs --log-level info)."""
        low = line.lower()
        with self._lock:
            if "performing transcription" in low and self.phase == "load":
                # Voice detection runs first; the "Progress:" lines start after it.
                self._enter("speech", "Detecting speech")
            elif "performing alignment" in low and self.phase != "align":
                self._enter("align", "Aligning words")
            elif self.phase == "transcribe" and self.last_pct >= 99.99 and "align" in low:
                self._enter("align_load", "Loading the alignment model")
            else:
                return
            self._emit()

    # -- internals (call with the lock held)
    def _enter(self, phase: str, msg: str) -> None:
        self.phase, self.base_msg, self.detail = phase, msg, ""
        self.phase_started = time.time()
        self.first_pct = None
        self.last_pct = -1.0
        self.frac = {"speech": self.load_end, "transcribe": self.load_end, "align_load": self.trans_end,
                     "align": self.trans_end}.get(phase, self.frac)

    def _emit(self) -> None:
        msg = self.base_msg + (f": {self.detail}" if self.detail else "")
        msg += f" ({_mmss(time.time() - self.phase_started)} so far)" if "left" not in msg else ""
        self._last_emit = time.time()
        self._progress(self.frac, msg)

    def _heartbeat(self) -> None:
        while not self._stop.wait(5):
            with self._lock:
                if time.time() - self._last_emit >= 5:
                    self._emit()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)



def cuda_available() -> bool:
    try:
        import torch  # noqa: WPS433 (heavy import only when needed)
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def pick_device(device: str, compute_type: str) -> tuple[str, str]:
    if device == "auto":
        device = "cuda" if cuda_available() else "cpu"
    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"
    return device, compute_type


def whisperx_cmd() -> list[str]:
    exe = shutil.which("whisperx")
    return [exe] if exe else [sys.executable, "-m", "whisperx"]


class _StepTracker:
    """Progress for a step that prints "Progress: x%" lines: message with ETA, plus a heartbeat."""

    def __init__(self, progress: Callable[[float, str], None], msg: str):
        self._progress, self.msg = progress, msg
        self.started = time.time()
        self.first: tuple[float, float] | None = None
        self.frac, self.detail = 0.0, ""
        self._stop = threading.Event()
        self._emit()
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()

    def whisper_progress(self, pct: float) -> None:
        now = time.time()
        self.first = self.first or (now, pct)
        self.frac, self.detail = pct / 100, f"{pct:.0f}%"
        t0, p0 = self.first
        if pct - p0 >= 2 and now - t0 >= 20:
            self.detail += f", about {_mmss((now - t0) * (100 - pct) / (pct - p0))} left"
        self._emit()

    def download(self, pct: int, done: str, total: str) -> str | None:
        self.detail = f"downloading model files (first run only): {pct}% of {total}"
        self._emit()
        return f"Downloading model files: {pct}% of {total}" if pct in (0, 100) else None

    def hint(self, line: str) -> None:
        pass

    def _emit(self) -> None:
        msg = self.msg + (f": {self.detail}" if self.detail else "")
        if "left" not in msg:
            msg += f" ({_mmss(time.time() - self.started)} so far)"
        self._progress(self.frac, msg)

    def _beat(self) -> None:
        while not self._stop.wait(5):
            self._emit()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


def _run(cmd: list[str], env: dict, tracker, log: Callable[[str], None], what: str) -> None:
    """Run a child process, feeding its output to the tracker and the job log. Raises on failure."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                            bufsize=1, env=env)
    recent: list[str] = []
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line.strip():
                continue
            m = PROGRESS_RE.search(line)
            if m:
                tracker.whisper_progress(float(m.group(1)))
                continue
            d = TQDM_RE.match(line)
            if d:
                msg = tracker.download(int(d.group(1)), d.group(2), d.group(3))
                if msg:
                    log(msg)
                continue
            tracker.hint(line)
            log(line)
            recent = (recent + [line])[-3:]
    finally:
        tracker.stop()
    rc = proc.wait()
    if rc != 0:
        hint = f": {recent[-1][:300]}" if recent else ""
        raise RuntimeError(f"{what} failed with exit code {rc}{hint}")


def transcribe(audio: Path, out_dir: Path, *, model: str, language: str, device: str, compute_type: str,
               batch_size: int, threads: int, log: Callable[[str], None],
               progress: Callable[[float, str], None]) -> Path:
    """Run WhisperX (transcription + word alignment); progress(fraction 0..1, message).
    Returns the JSON transcript path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = whisperx_cmd() + [
        str(audio), "--model", model, "--language", language, "--device", device,
        "--compute_type", compute_type, "--batch_size", str(batch_size),
        "--output_format", "json", "--output_dir", str(out_dir),
        "--print_progress", "True", "--verbose", "False", "--log-level", "info",
    ]
    if threads > 0:
        cmd += ["--threads", str(threads)]
    log("$ " + " ".join(cmd))
    _run(cmd, dict(os.environ, PYTHONUNBUFFERED="1"), _Tracker(progress), log, "WhisperX")
    out = out_dir / (audio.stem + ".json")
    if not out.exists():
        found = sorted(out_dir.glob("*.json"))
        if not found:
            raise RuntimeError("WhisperX finished but wrote no JSON transcript")
        out = found[0]
    return out


# ---------------------------------------------------------------- speaker guessing (diarization)

class DiarizeAccessError(RuntimeError):
    """Hugging Face won't hand this server the speaker model: fixing it needs a person, not a retry."""


def access_help(model: str) -> str:
    return (f"Sign in to huggingface.co as the account that made HF_TOKEN, open https://huggingface.co/{model} "
            "and accept the conditions (access is usually granted at once). A fine-grained token also needs "
            "\"Read access to contents of all public gated repos you can access\"; a classic Read token works as it is. "
            "Then press Retry.")


def check_diarize_access(model: str, token: str, log: Callable[[str], None]) -> None:
    """Ask Hugging Face, in a second or two, whether HF_TOKEN may download the speaker model.

    Raises DiarizeAccessError when it clearly may not. If Hugging Face can't be reached the check only
    logs a warning: the model may already be cached, and diarization will report any real problem itself.
    """
    model = model or DEFAULT_DIARIZE_MODEL
    if Path(model).exists() or "/" not in model:
        return  # a local model folder: nothing to ask Hugging Face
    import httpx
    url = f"https://huggingface.co/{model}/resolve/main/config.yaml"
    try:
        r = httpx.head(url, headers={"Authorization": f"Bearer {token}"} if token else {},
                       timeout=15, follow_redirects=False)
    except httpx.HTTPError as e:
        log(f"WARNING: couldn't reach Hugging Face to check access to {model} ({e}); trying anyway")
        return
    code = r.headers.get("x-error-code", "")
    if r.status_code < 400:
        log(f"Hugging Face access to {model}: OK")
        return
    if code == "GatedRepo" or r.status_code in (401, 403):
        # Hugging Face answers a gated model the same way for a bad token and for terms not accepted.
        if not _token_valid(token):
            raise DiarizeAccessError("Hugging Face rejected HF_TOKEN (wrong, expired or deleted token). Create a Read "
                                     "token at https://huggingface.co/settings/tokens, put it in the server's .env as "
                                     "HF_TOKEN and restart the server, then press Retry.")
        raise DiarizeAccessError(f"Hugging Face refused the speaker model {model}: the account behind HF_TOKEN "
                                 f"hasn't been given access to it yet. {access_help(model)}")
    if code == "RepoNotFound" or r.status_code == 404:
        log(f"WARNING: Hugging Face says {model} doesn't exist or has no config.yaml (check DIARIZE_MODEL); trying anyway")
    else:
        log(f"WARNING: Hugging Face answered HTTP {r.status_code} when checking {model}; trying anyway")


def _token_valid(token: str) -> bool:
    """Does Hugging Face accept this token at all? (True if it can't tell, so the access advice is shown.)"""
    if not token:
        return False
    import httpx
    try:
        r = httpx.get("https://huggingface.co/api/whoami-v2", headers={"Authorization": f"Bearer {token}"}, timeout=15)
    except httpx.HTTPError:
        return True
    return r.status_code != 401


def diarize(audio: Path, transcript: Path, out: Path, *, device: str, log: Callable[[str], None],
            progress: Callable[[float, str], None], min_speakers: int | None = None,
            max_speakers: int | None = None, diarize_model: str = "", hf_token: str = "") -> Path:
    """Label each segment/word of a finished transcript with a speaker (SPEAKER_00, ...).

    The Hugging Face token is passed in the environment, never on the command line (which is logged)."""
    cmd = [sys.executable, "-m", "app.pipeline.diarize_step", str(audio), str(transcript), str(out),
           "--device", device]
    if diarize_model:
        cmd += ["--model", diarize_model]
    if min_speakers:
        cmd += ["--min", str(min_speakers)]
    if max_speakers:
        cmd += ["--max", str(max_speakers)]
    log("$ " + " ".join(cmd))
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    if hf_token:
        env["HF_TOKEN"] = hf_token
    try:
        _run(cmd, env, _StepTracker(progress, "Identifying speakers"), log, "Speaker guessing")
    except RuntimeError as e:
        text = str(e)
        if any(k in text.lower() for k in ("gated", "401", "403", "restricted", "accept the user conditions")):
            model = diarize_model or DEFAULT_DIARIZE_MODEL
            raise DiarizeAccessError(f"{text}. {access_help(model)}") from e
        raise
    if not out.exists():
        raise RuntimeError("Speaker guessing finished but wrote no transcript")
    return out
