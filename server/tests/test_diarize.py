"""Speaker guessing: the up-front Hugging Face access check and how failures are reported.

No network and no WhisperX: Hugging Face's answers and the child process are faked."""
import httpx
import pytest

from app.pipeline import transcribe

MODEL = transcribe.DEFAULT_DIARIZE_MODEL


def fake_head(status: int, error_code: str = ""):
    def head(url, headers=None, **kw):
        assert url == f"https://huggingface.co/{MODEL}/resolve/main/config.yaml"
        return httpx.Response(status, headers={"x-error-code": error_code} if error_code else {})
    return head


def test_access_ok(monkeypatch):
    monkeypatch.setattr(httpx, "head", fake_head(302))
    logs = []
    transcribe.check_diarize_access("", "hf_x", logs.append)
    assert "OK" in logs[0]


def fake_whoami(status: int):
    def get(url, headers=None, **kw):
        assert url == "https://huggingface.co/api/whoami-v2"
        return httpx.Response(status)
    return get


def test_terms_not_accepted_fails_fast_with_the_fix(monkeypatch):
    monkeypatch.setattr(httpx, "head", fake_head(401, "GatedRepo"))   # what Hugging Face really answers
    monkeypatch.setattr(httpx, "get", fake_whoami(200))                # ...for a valid token
    with pytest.raises(transcribe.DiarizeAccessError) as e:
        transcribe.check_diarize_access("", "hf_x", print)
    msg = str(e.value)
    assert f"https://huggingface.co/{MODEL}" in msg and "accept the conditions" in msg and "fine-grained" in msg


def test_bad_token_says_so(monkeypatch):
    monkeypatch.setattr(httpx, "head", fake_head(401, "GatedRepo"))   # same answer as above...
    monkeypatch.setattr(httpx, "get", fake_whoami(401))                # ...but whoami rejects the token
    with pytest.raises(transcribe.DiarizeAccessError, match="rejected HF_TOKEN"):
        transcribe.check_diarize_access("", "hf_x", print)


def test_unreachable_or_odd_answers_only_warn(monkeypatch):
    def offline(*a, **kw):
        raise httpx.ConnectError("no route")
    logs = []
    monkeypatch.setattr(httpx, "head", offline)
    transcribe.check_diarize_access("", "hf_x", logs.append)
    monkeypatch.setattr(httpx, "head", fake_head(404, "RepoNotFound"))
    transcribe.check_diarize_access("", "hf_x", logs.append)
    monkeypatch.setattr(httpx, "head", fake_head(500))
    transcribe.check_diarize_access("", "hf_x", logs.append)
    assert len(logs) == 3 and all(line.startswith("WARNING") for line in logs)


def test_gated_error_during_diarization_gets_the_fix(monkeypatch, tmp_path):
    def failing_run(cmd, env, tracker, log, what):
        tracker.stop()
        assert env["HF_TOKEN"] == "hf_x" and "hf_x" not in " ".join(cmd)   # token never on the logged command line
        raise RuntimeError(f"{what} failed with exit code 1: 403 Client Error. Cannot access gated repo")
    monkeypatch.setattr(transcribe, "_run", failing_run)
    with pytest.raises(transcribe.DiarizeAccessError, match="accept the conditions"):
        transcribe.diarize(tmp_path / "a.wav", tmp_path / "t.json", tmp_path / "o.json", device="cpu",
                           log=lambda m: None, progress=lambda f, m: None, hf_token="hf_x")


def test_other_diarization_errors_pass_through(monkeypatch, tmp_path):
    def failing_run(cmd, env, tracker, log, what):
        tracker.stop()
        raise RuntimeError(f"{what} failed with exit code 137: Killed")
    monkeypatch.setattr(transcribe, "_run", failing_run)
    with pytest.raises(RuntimeError) as e:
        transcribe.diarize(tmp_path / "a.wav", tmp_path / "t.json", tmp_path / "o.json", device="cpu",
                           log=lambda m: None, progress=lambda f, m: None)
    assert not isinstance(e.value, transcribe.DiarizeAccessError)


def test_child_output_becomes_progress_and_log(tmp_path):
    import os
    import sys
    script = "import sys; print('Loading'); print('Progress: 50.0%'); print('boom'); sys.exit(2)"
    logs, prog = [], []
    tracker = transcribe._StepTracker(lambda f, m: prog.append((f, m)), "Identifying speakers")
    with pytest.raises(RuntimeError, match="exit code 2: boom"):
        transcribe._run([sys.executable, "-c", script], dict(os.environ), tracker, logs.append, "Test step")
    assert logs == ["Loading", "boom"] and any(f == 0.5 and "50%" in m for f, m in prog)
