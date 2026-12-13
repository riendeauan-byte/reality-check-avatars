#!/usr/bin/env python3
"""Batch voice-conversion: load the seed-vc models ONCE, then convert every clip
in a folder. The old convert_clips.sh relaunched inference.py per clip, reloading
~4 models each time (the ~minutes-per-clip killer). This keeps the proven
prep (demucs vocal isolation) + post (authority chain + 2-pass loudnorm) but
amortizes model loading across the whole batch.

Usage: venv310/bin/python prep/batch_convert.py <clips-dir> [voice]
Env: DIFFUSION_STEPS (50), SEMITONES (-2), CFG_RATE (0.6)
"""
import sys, os, glob, json, time, types, tempfile, subprocess, gc

ROOT = "/Users/antoineriendeau/reality-check-avatars"
SV = f"{ROOT}/prep/seed-vc"
sys.path.insert(0, SV)
os.chdir(SV)  # inference.load_models resolves checkpoints relative to here

import inference  # noqa: E402

INPUT = sys.argv[1]
VOICE = sys.argv[2] if len(sys.argv) > 2 else "ruckus"
STEPS = int(os.environ.get("DIFFUSION_STEPS", "50"))
SEMI = int(os.environ.get("SEMITONES", "-2"))
CFG = float(os.environ.get("CFG_RATE", "0.6"))
REF = f"{ROOT}/prep/voices/{VOICE}.wav"
if not os.path.exists(REF):
    REF = f"{ROOT}/prep/reference.wav"
WORK = tempfile.mkdtemp(prefix="rc-batch-")
OUTDIR = f"{ROOT}/audio/{VOICE}"
for d in (f"{WORK}/src", f"{WORK}/vc", f"{WORK}/sep", OUTDIR):
    os.makedirs(d, exist_ok=True)

def sh(*a):
    return subprocess.run(a, capture_output=True)

REFW = f"{WORK}/reference.wav"
sh("ffmpeg", "-y", "-v", "error", "-i", REF, "-ac", "1", "-ar", "44100", REFW)

base = types.SimpleNamespace(
    source="", target=REFW, output=f"{WORK}/vc",
    diffusion_steps=STEPS, length_adjust=1.0, inference_cfg_rate=CFG,
    f0_condition=True, auto_f0_adjust=False, semi_tone_shift=SEMI,
    checkpoint=None, config=None, fp16=False,
)
print(f"loading models once (steps={STEPS}, semitones={SEMI})...", flush=True)
t0 = time.time()
models = inference.load_models(base)
print(f"models loaded in {time.time() - t0:.0f}s", flush=True)

CH = "aresample=48000,highpass=f=55,acompressor=threshold=-20dB:ratio=2.5:attack=12:release=180:makeup=3dB"

def post(inwav, outopus):
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-y", "-i", inwav,
         "-af", f"{CH},loudnorm=I=-16:TP=-1.5:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True)
    txt = p.stderr
    try:
        d = json.loads(txt[txt.rfind("{"):txt.rfind("}") + 1])
    except Exception:
        return False
    a = (f"measured_I={d['input_i']}:measured_TP={d['input_tp']}:"
         f"measured_LRA={d['input_lra']}:measured_thresh={d['input_thresh']}")
    return subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", inwav,
         "-af", f"{CH},loudnorm=I=-16:TP=-1.5:linear=true:{a}",
         "-ar", "48000", "-c:a", "libopus", "-b:a", "96k", outopus]).returncode == 0

clips = []
for ext in ("*.m4a", "*.mp4", "*.mov", "*.mp3", "*.wav", "*.webm"):
    clips += glob.glob(os.path.join(INPUT, ext))
clips = sorted(clips)
print(f"{len(clips)} clips to convert", flush=True)

ok = skip = 0
for f in clips:
    name = os.path.splitext(os.path.basename(f))[0]
    outopus = f"{OUTDIR}/{name}.opus"
    if os.path.exists(outopus):
        print(f"have  {name}", flush=True); ok += 1; continue
    t = time.time()
    src = f"{WORK}/src/src-{name}.wav"
    if sh("ffmpeg", "-y", "-v", "error", "-i", f, "-vn", "-ac", "1", "-ar", "44100", src).returncode != 0:
        print(f"skip  {name} (extract)", flush=True); skip += 1; continue
    vsrc = src
    sh(f"{SV}/venv310/bin/python", "-m", "demucs", "--two-stems=vocals", "-n", "htdemucs", "-o", f"{WORK}/sep", src)
    voc = f"{WORK}/sep/htdemucs/src-{name}/vocals.wav"
    if os.path.exists(voc):
        vsrc = f"{WORK}/src/voc-{name}.wav"
        sh("ffmpeg", "-y", "-v", "error", "-i", voc, "-ac", "1", "-ar", "44100", vsrc)
    a = types.SimpleNamespace(**vars(base)); a.source = vsrc
    try:
        inference.main(a, models)
    except Exception as e:
        print(f"skip  {name} (vc: {e})", flush=True); skip += 1; continue
    vstem = os.path.splitext(os.path.basename(vsrc))[0]
    vcs = sorted(glob.glob(f"{WORK}/vc/vc_{vstem}_*.wav"), key=os.path.getmtime)
    if not vcs:
        print(f"skip  {name} (no vc out)", flush=True); skip += 1; continue
    if post(vcs[-1], outopus):
        print(f"ok    {name}  ({time.time() - t:.0f}s)", flush=True); ok += 1
    else:
        print(f"skip  {name} (post)", flush=True); skip += 1
    # free MPS/torch memory between clips so it doesn't accumulate and thrash
    try:
        import torch
        torch.mps.empty_cache()
        if hasattr(torch.mps, "synchronize"):
            torch.mps.synchronize()
    except Exception:
        pass
    gc.collect()

print(f"done: {ok} ok, {skip} skipped -> {OUTDIR}", flush=True)
