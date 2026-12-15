"""IndexTTS-2.5 worker. Runs inside IndexTTS's own environment (third_party/index-tts/.venv),
so it must not import yt_jp_redub.

Protocol: one JSON request per line on stdin, one JSON reply per line on the original stdout.
IndexTTS's own prints are redirected to stderr.

Request:  {"id": 1, "text": "...", "ref": "ref.wav", "out": "out.wav", "lang": "JA",
           "min_sec": 2.0, "max_sec": 2.5, "min_factor": 0.8, "max_factor": 1.2,
           "emo_alpha": 1.0, "max_mel_tokens": 200 | null, "num_beams": 1 | null}
          The take lasts min_sec to max_sec (max_sec wins if they cross): spoken at its natural pace
          when that lands in between, else sped up or slowed just enough, by min_factor to max_factor
          of its natural length.
Reply:    {"id": 1, "ok": true, "sec": 0.83, "factor": 1.0} or {"id": 1, "ok": false, "error": "..."}
First line on startup: {"ready": true, "device": "cuda:0"}
"""

import argparse
import json
import os
import sys
import time
import traceback

proto = None  # the original stdout, kept for the protocol when main() points stdout at stderr


def reply(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


SEC_PER_FRAME = 256 / 22050  # one mel frame of IndexTTS's output
SEGMENT_GAP = 0.2  # the silence IndexTTS puts between the segments of a long text
shares = [1.0]  # each segment's part of the text being spoken, noted as IndexTTS splits it


class Pace(float):
    """Passed as IndexTTS's duration_factor, which it multiplies each text segment's natural length
    in mel frames by, after the speech tokens are generated: so the pace is chosen knowing how long
    the take would run, instead of from a guess before it. Anywhere else it is a plain 1.0."""

    def __new__(cls, *_):
        return super().__new__(cls, 1.0)

    def __init__(self, min_sec, max_sec, min_factor, max_factor):
        self.window, self.limits = (min_sec, max_sec), (min_factor, max_factor)
        self.calls, self.natural, self.sec = 0, 0.0, 0.0

    def __rmul__(self, frames):
        i = min(self.calls, len(shares) - 1)
        # this segment's part of the time the segments before it left: their lengths don't follow
        # their share of the text, so each later one makes up for them
        part = shares[i] / sum(shares[i:])
        spoken = self.sec + SEGMENT_GAP * (len(shares) - 1)
        lo, hi = (max(0.0, x - spoken) * part for x in self.window)
        natural = max(frames * SEC_PER_FRAME, 1e-3)
        factor = min(max(min(max(natural, lo), hi) / natural, self.limits[0]), self.limits[1])
        self.calls += 1
        self.natural, self.sec = self.natural + natural, self.sec + natural * factor
        return frames * factor


def main():
    global proto
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", default="checkpoints")
    ap.add_argument("--bf16", action="store_true")
    ap.add_argument("--device", default=None)
    args = ap.parse_args()

    import torch
    from indextts.infer_v2_5 import IndexTTS2
    from transformers import Wav2Vec2BertModel

    # w2v-bert only gives the reference voice's features, from its 17th layer: the 7 layers after it
    # are dead weight, and in fp16 the features match fp32's to 0.4%. 1.4 GB less VRAM in all
    half = torch.cuda.is_available() and (args.device or "cuda").startswith("cuda")
    load = Wav2Vec2BertModel.from_pretrained
    Wav2Vec2BertModel.from_pretrained = lambda *a, **k: load(
        *a, num_hidden_layers=17, torch_dtype=torch.float16 if half else None, **k
    )
    tts = IndexTTS2(
        cfg_path=os.path.join(args.model_dir, "config.yaml"),
        model_dir=args.model_dir,
        use_bf16=args.bf16,
        device=args.device,
    )
    if half:
        get_emb = tts.get_emb
        tts.get_emb = lambda features, mask: get_emb(features.half(), mask)

    def noting_shares(split):
        def wrapped(text, *a, **k):
            segments = split(text, *a, **k)
            if len(segments) > 1:
                shares[:] = [len(s) / sum(map(len, segments)) for s in segments]
            return segments

        return wrapped

    # a long text is split by tokens, or on GPUs under 10 GB by punctuation, each piece then voiced alone
    tts.split_text_by_tokens = noting_shares(tts.split_text_by_tokens)
    tts.split_text_by_punctuation = noting_shares(tts.split_text_by_punctuation)
    reply({"ready": True, "device": str(tts.device)})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req, t0 = {}, time.time()
        try:
            req = json.loads(raw)
            if req.get("cmd") == "quit":
                break
            # generation settings: a cap on the speech tokens keeps very short texts from running on into
            # babble; one beam is ~20% faster than IndexTTS's default three at the same quality
            gen = {k: int(req[k]) for k in ("max_mel_tokens", "num_beams") if req.get(k)}
            shares[:] = [1.0]
            pace = Pace(*(float(req[k]) for k in ("min_sec", "max_sec", "min_factor", "max_factor")))
            tts.infer(
                spk_audio_prompt=req["ref"],
                text=req["text"],
                output_path=req["out"],
                lang=req.get("lang", "JA"),
                emo_alpha=float(req.get("emo_alpha", 1.0)),
                duration_factor=pace,
                verbose=False,
                **gen,
            )
            if not os.path.exists(req["out"]):
                raise RuntimeError("no audio produced")
            if not pace.calls:  # IndexTTS no longer uses it that way: every take at its natural pace
                raise RuntimeError("this IndexTTS version ignores the pace; run setup for the tested one")
            factor = round(pace.sec / pace.natural, 3)
            reply({"id": req.get("id"), "ok": True, "sec": round(time.time() - t0, 3), "factor": factor})
        except Exception as e:  # keep serving after a bad line
            traceback.print_exc()
            reply({"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
