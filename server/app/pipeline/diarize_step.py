"""Speaker guessing (diarization) on a finished transcript, as its own step.

Run by transcribe.diarize() in a child process (so pyannote's memory goes away with it):
    python -m app.pipeline.diarize_step <audio> <transcript.json> <out.json> --device cpu [--model M] [--min N] [--max N]

WhisperX's CLI can transcribe and diarize in one run, but then a diarization failure throws away the
transcript. Doing it separately means the transcript is cached first and a retry only redoes this step.
The Hugging Face token comes from the HF_TOKEN environment variable, never the command line.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("transcript")
    ap.add_argument("out")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--model", default="")
    ap.add_argument("--min", type=int, default=0)
    ap.add_argument("--max", type=int, default=0)
    a = ap.parse_args(argv)

    from whisperx.diarize import DiarizationPipeline, assign_word_speakers  # heavy: only in this process

    with open(a.transcript, encoding="utf-8") as f:
        result = json.load(f)
    print("Loading the speaker model", flush=True)
    pipeline = DiarizationPipeline(model_name=a.model or None, token=os.environ.get("HF_TOKEN") or None,
                                   device=a.device)
    print("Performing diarization...", flush=True)
    segments = pipeline(a.audio, min_speakers=a.min or None, max_speakers=a.max or None,
                        progress_callback=lambda pct: print(f"Progress: {pct:.1f}%", flush=True))
    result = assign_word_speakers(segments, result)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    print(f"Found {segments['speaker'].nunique() if len(segments) else 0} speaker(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
