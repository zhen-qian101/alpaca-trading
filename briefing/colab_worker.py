#!/usr/bin/env python3
"""Offload host-mode Qwen3-TTS + LTX-2.3 clip generation to Google Colab.

Uses the official ``google-colab-cli`` (``~/.local/bin/colab``) with isolated
Application Default Credentials stored at ``~/.config/alpaca/colab/adc.json``
(mode ``0600``), keeping the primary Colab subscriber's OAuth grant completely
separate from local ``gcloud``, Antigravity CLI, broker keys, Ollama device
keys, and YouTube upload credentials.

Design invariants:
1. **Local-only secrets stay local.** Only ``day_keyframe.png``, the presenter's
   short voice-clone reference WAV, pure briefing render modules, and the text
   prompts leave this host. Broker keys, ``127.0.0.1:8787`` ``desk_probe``,
   Ollama cloud device keys, and ``briefing/.youtube/`` never touch Colab.
2. **Single-exec streaming + guaranteed VM teardown.** Runs the entire remote
   batch inside ONE ``colab exec`` session (avoiding ``jupyter-kernel-client``
   re-attach drops) while streaming ``COLAB_ARTIFACT_TTS:<id>`` and
   ``COLAB_ARTIFACT_CLIP:<id>`` markers so the host immediately downloads and
   cache-stamps each WAV/SRT and ``ltx_ia2v.mp4`` over REST ``/api/contents/``
   as soon as each slide finishes. Every allocated VM is wrapped in both
   ``try ... finally: colab stop`` and an ``atexit`` guard.
3. **Automatic local fallback.** If Colab capacity is unavailable, credentials
   are absent, or a runtime is preempted mid-batch, ``generate.py`` seamlessly
   renders only the remaining uncached clips on the local GPU.

CLI usage:
    .venv/bin/python -m briefing.colab_worker auth              # interactive 1-step OAuth
    .venv/bin/python -m briefing.colab_worker auth --print-url  # step 1: print consent URL
    .venv/bin/python -m briefing.colab_worker auth --code CODE  # step 2: save ADC + verify
    .venv/bin/python -m briefing.colab_worker status            # whoami + compute units + sessions
    .venv/bin/python -m briefing.colab_worker smoke --gpu A100  # 30s GPU allocate + nvidia-smi + stop
    .venv/bin/python -m briefing.colab_worker stop-all          # stop any active sessions
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "briefing" / "config.json"

# Pinned revisions matching local /mnt/sandisk/ComfyUI-h3 production server.
COMFYUI_REPO = "https://github.com/comfyanonymous/ComfyUI.git"
COMFYUI_COMMIT = "b1693ecba9f5b65f8c80ab36b195ab963ec92413"  # v0.30.0
KJNODES_REPO = "https://github.com/kijai/ComfyUI-KJNodes.git"
KJNODES_COMMIT = "60cd6bc1870db94c6eeb05fbe455147a8e91c4e9"

# Public, ungated Hugging Face artifacts verified byte-for-byte against local NVMe.
LTX_WEIGHTS = [
    (
        "Lightricks/LTX-2.3-fp8",
        "ltx-2.3-22b-dev-fp8.safetensors",
        "checkpoints/ltx-2.3-22b-dev-fp8.safetensors",
        29_145_431_166,
    ),
    (
        "Comfy-Org/ltx-2",
        "split_files/text_encoders/gemma_3_12B_it_fp4_mixed.safetensors",
        "text_encoders/gemma_3_12B_it_fp4_mixed.safetensors",
        9_447_702_218,
    ),
    (
        "Kijai/LTX2.3_comfy",
        "loras/ltx-2.3-22b-distilled-1.1_lora-dynamic_fro09_avg_rank_111_bf16.safetensors",
        "loras/ltx_2.3_22b_distilled_1.1_lora_dynamic_fro09_avg_rank_111_bf16.safetensors",
        2_741_024_390,
    ),
    (
        "AviadDahan/LTX-2.3-ID-LoRA-TalkVid-3K",
        "lora_weights.safetensors",
        "loras/ltx-2.3-id-lora-talkvid-3k.safetensors",
        1_157_884_304,
    ),
    (
        "Kijai/LTX2.3_comfy",
        "loras/LTX-2.3-OmniNFT-RL-Lora_bf16.safetensors",
        "loras/LTX-2.3-OmniNFT-RL-Lora_bf16.safetensors",
        616_948_520,
    ),
    (
        "Lightricks/LTX-2.3",
        "ltx-2.3-spatial-upscaler-x2-1.1.safetensors",
        "latent_upscale_models/ltx-2.3-spatial-upscaler-x2-1.1.safetensors",
        995_743_560,
    ),
]
REALESRGAN_URL = (
    "https://github.com/xinntao/Real-ESRGAN/releases/download/"
    "v0.2.1/RealESRGAN_x2plus.pth"
)
REALESRGAN_BYTES = 67_061_725

_ESRGAN_RUNNER_SRC = r"""
import json, re, subprocess, threading, time
from pathlib import Path
import numpy as np
import torch
import imageio_ffmpeg
from spandrel import ModelLoader

def _read_exact(stream, n: int) -> bytes:
    chunks, rem = [], n
    while rem > 0:
        chunk = stream.read(rem)
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
    return b"".join(chunks)

ff = imageio_ffmpeg.get_ffmpeg_exe()
WORK = Path("/content/work")
manifest = json.loads((WORK / "inputs" / "jobs.json").read_text())
cw, ch = int(manifest["canvas"][0]), int(manifest["canvas"][1])
u_jobs = [j for j in manifest["jobs"] if j.get("need_upscale")]

desc = ModelLoader().load_from_file("/content/RealESRGAN_x2plus.pth").eval().to("cuda")
use_half = bool(getattr(desc, "supports_half", False))
if use_half:
    desc = desc.half()
scale = int(desc.scale)

for idx, job in enumerate(u_jobs, 1):
    sid = job["safe_id"]
    outdir = WORK / "out" / sid
    outdir.mkdir(parents=True, exist_ok=True)
    src = outdir / "ltx_ia2v.mp4"
    if not src.exists():
        src = WORK / "inputs" / f"raw_{sid}.mp4"
    dest = outdir / f"ltx_ia2v_{cw}x{ch}.mp4"

    pr = subprocess.run([ff, "-i", str(src)], capture_output=True, text=True)
    m_dim = re.search(r"Video:.*?(\d{3,4})x(\d{3,4})", pr.stderr)
    sw, sh = (int(m_dim.group(1)), int(m_dim.group(2))) if m_dim else (1280, 704)
    m_fps = re.search(r"(\d+(?:\.\d+)?) fps", pr.stderr)
    fps = m_fps.group(1) if m_fps else "24"
    ow, oh = sw * scale, sh * scale

    print(
        f"  [colab-upscale] {idx}/{len(u_jobs)} {job['id']}: "
        f"{sw}x{sh} -> {cw}x{ch} (RealESRGAN x{scale}) …",
        flush=True,
    )
    stop_hb = threading.Event()
    t0 = time.time()
    def _hb(s_id=job["id"], start_t=t0, ev=stop_hb):
        while not ev.wait(20.0):
            print(f"  [colab-upscale] {s_id}: upscaling … {int(time.time() - start_t)}s", flush=True)
    th = threading.Thread(target=_hb, daemon=True)
    th.start()

    vf_args = ["-vf", f"scale={cw}:{ch}:flags=lanczos"] if (ow, oh) != (cw, ch) else []
    dec = subprocess.Popen(
        [ff, "-v", "error", "-i", str(src), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE,
    )
    enc = subprocess.Popen(
        [ff, "-v", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{ow}x{oh}",
         "-r", fps, "-i", "-",
         "-i", str(src), "-map", "0:v", "-map", "1:a?",
         *vf_args,
         "-c:v", "libx264", "-crf", "16", "-preset", "fast",
         "-pix_fmt", "yuv420p", "-c:a", "copy",
         "-fps_mode", "passthrough", str(dest)],
        stdin=subprocess.PIPE,
    )
    nbytes = sw * sh * 3
    batch_n = 2
    try:
        assert dec.stdout is not None and enc.stdin is not None
        with torch.inference_mode():
            while True:
                frames = []
                for _ in range(batch_n):
                    buf = _read_exact(dec.stdout, nbytes)
                    if len(buf) < nbytes:
                        break
                    frames.append(np.frombuffer(buf, np.uint8).reshape(sh, sw, 3).copy())
                if not frames:
                    break
                arr = np.stack(frames, axis=0)
                x = torch.from_numpy(arr).to("cuda", non_blocking=True).permute(0, 3, 1, 2)
                x = x.to(torch.float16 if use_half else torch.float32) / 255.0
                y = desc(x.contiguous())
                out_np = (y.clamp(0, 1) * 255.0).to(torch.uint8).permute(0, 2, 3, 1).cpu().numpy()
                enc.stdin.write(out_np.tobytes())
    finally:
        stop_hb.set()
        if enc.stdin:
            enc.stdin.close()
        enc_rc = enc.wait()
        dec.wait()
    if enc_rc != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise SystemExit(f"RealESRGAN upscale failed for {job['id']} (enc exit {enc_rc})")
    print(
        f"  [colab-upscale] {job['id']}: done in {time.time() - t0:.1f}s "
        f"({dest.stat().st_size / 1e6:.2f} MB)",
        flush=True,
    )
    if not manifest.get("assembly"):
        print(f"COLAB_ARTIFACT_UPSCALE:{sid}", flush=True)
"""

_ASSEMBLE_RUNNER_SRC = r"""
import json, os, re, shutil, subprocess, sys, tempfile, threading, time
from datetime import datetime, timezone
from pathlib import Path
import soundfile as sf

os.environ["CI"] = "1"
os.environ["NO_COLOR"] = "1"
WORK = Path("/content/work")
sys.path.insert(0, str(WORK))

from briefing import generate as G
from briefing import host_briefing as HB

G.WORK = Path("/content/hf_work")
(G.WORK / "assets").mkdir(parents=True, exist_ok=True)

manifest = json.loads((WORK / "inputs" / "jobs.json").read_text())
assembly = manifest["assembly"]
acfg = assembly["cfg"]
date = assembly["date"]
stem = assembly["stem"]
cw, ch = int(manifest["canvas"][0]), int(manifest["canvas"][1])
kf = WORK / "inputs" / manifest["keyframe_name"]
out_root = WORK / "out"
out_root.mkdir(parents=True, exist_ok=True)

def _resolve_audio(sid: str):
    wav = out_root / f"audio_{sid}.wav"
    if not wav.is_file():
        wav = WORK / "inputs" / f"audio_{sid}.wav"
    srt = out_root / f"audio_{sid}.srt"
    if not srt.is_file():
        srt = WORK / "inputs" / f"audio_{sid}.srt"
    x, sr = sf.read(wav)
    return wav, srt, len(x) / sr

def _resolve_clip(sid: str) -> Path:
    for cand in (
        out_root / sid / f"ltx_ia2v_{cw}x{ch}.mp4",
        WORK / "inputs" / f"up_{sid}.mp4",
        out_root / sid / "ltx_ia2v.mp4",
        WORK / "inputs" / f"raw_{sid}.mp4",
    ):
        if cand.is_file():
            return cand
    raise SystemExit(f"missing rendered host clip for {sid}")

def _parse_cues(srt_path: Path) -> list:
    cues = []
    txt = srt_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    for m in re.finditer(
        r"(\d+):(\d+):(\d+),(\d+) --> (\d+):(\d+):(\d+),(\d+)\n(.+)", txt
    ):
        g_ = [int(v) for v in m.groups()[:8]]
        cues.append((
            g_[0] * 3600 + g_[1] * 60 + g_[2] + g_[3] / 1000.0,
            g_[4] * 3600 + g_[5] * 60 + g_[6] + g_[7] / 1000.0,
            m.group(9),
        ))
    return cues

desk_clip_path = None
desk_meta = None
desk_dg = assembly.get("desk_dg")
desk_payload = assembly.get("desk_payload")
desk_png = WORK / "inputs" / "desk.png"
if desk_dg and desk_payload and desk_png.is_file():
    desk_payload = dict(desk_payload)
    desk_payload["image"] = {**(desk_payload.get("image") or {}), "path": str(desk_png)}
    wav_d, srt_d, dur_d = _resolve_audio("DESK")
    cues_d = _parse_cues(srt_d)
    if not cues_d:
        cues_d = [(0.0, dur_d, assembly.get("desk_line", ""))]
    hclip_d = _resolve_clip("DESK")
    dest_d = out_root / "clip_DESK.mp4"
    print(f"  [colab-hf] rendering DESK slide ({dur_d:.1f}s) …", flush=True)
    stop_dhb = threading.Event()
    t0_d = time.time()
    def _dhb(start_t=t0_d, ev=stop_dhb):
        while not ev.wait(20.0):
            print(f"  [colab-hf] DESK: rendering … {int(time.time() - start_t)}s", flush=True)
    threading.Thread(target=_dhb, daemon=True).start()
    try:
        ok_d = HB.render_desk_scene(
            desk_payload, desk_dg, cues_d, wav_d, srt_d, hclip_d, acfg, date, dest_d, keyframe=kf
        )
    finally:
        stop_dhb.set()
    if ok_d and dest_d.is_file():
        desk_clip_path = dest_d
        desk_meta = {
            "symbol": "DESK",
            "clip_file": dest_d.name,
            "duration_s": round(dur_d, 2),
            "bias": None,
            "mood": assembly.get("desk_mood", "calm"),
            "headline": "Her account, live",
        }

clip_paths = []
clips_meta = []
scenes_spec = assembly["scenes"]
for idx, sc in enumerate(scenes_spec, 1):
    sym = sc["symbol"]
    sid = sc["safe_id"]
    wav_s, srt_s, dur_s = _resolve_audio(sid)
    hclip_s = _resolve_clip(sid)
    sc_run = dict(sc)
    sc_run["host_keyframe"] = kf
    sc_run["host"] = {"en": {"keyframe": kf}}
    imgs = G.generate_images([sc_run], out_root, acfg)[sym]
    dest_s = out_root / f"clip_{sid}.mp4"
    print(f"  [colab-hf] slide {idx}/{len(scenes_spec)}: {sym} ({dur_s:.1f}s) …", flush=True)
    stop_shb = threading.Event()
    t0_s = time.time()
    def _shb(s_name=sym, start_t=t0_s, ev=stop_shb):
        while not ev.wait(20.0):
            print(f"  [colab-hf] {s_name}: compositing … {int(time.time() - start_t)}s", flush=True)
    threading.Thread(target=_shb, daemon=True).start()
    try:
        G.render_clip(sc_run, wav_s, srt_s, imgs, dur_s, acfg, date, dest_s, pip=hclip_s)
    finally:
        stop_shb.set()
    clip_paths.append(dest_s)
    d_info = sc.get("director")
    clips_meta.append({
        "symbol": sym,
        "clip_file": f"clip_{sid}.mp4",
        "duration_s": round(dur_s, 2),
        "bias": sc.get("bias"),
        **({"mood": sc["mood"]} if sc.get("mood") else {}),
        "headline": (
            d_info["title"] if d_info and d_info.get("title") else G.headline_text(sc["note"])
        ),
    })
    if sym == "OVERVIEW" and desk_clip_path is not None:
        clip_paths.append(desk_clip_path)
        if desk_meta is not None:
            clips_meta.append(desk_meta)

final_mp4 = out_root / f"{stem}.mp4"
print(f"  [colab-hf] concatenating {len(clip_paths)} clip(s) + EBU R128 loudnorm -> {final_mp4.name} …", flush=True)
G.concat_clips(clip_paths, final_mp4, acfg)
final_dur = round(G._duration(final_mp4), 2)
(out_root / "assembled_meta.json").write_text(
    json.dumps({"duration_s": final_dur, "clips_meta": clips_meta}, ensure_ascii=False, indent=2)
)
print(f"  [colab-hf] assembled {final_mp4.name} ({final_dur:.1f}s, {final_mp4.stat().st_size / 1e6:.2f} MB)", flush=True)
print("COLAB_ARTIFACT_ASSEMBLED", flush=True)

yt_spec = assembly.get("youtube")
if yt_spec:
    tok_path = Path("/content/yt_ephemeral_token.json")
    tok_path.unlink(missing_ok=True)
    print("COLAB_READY_FOR_YOUTUBE", flush=True)
    t_wait = time.time()
    tok_payload = None
    while (time.time() - t_wait) < 120.0:
        if tok_path.is_file() and tok_path.stat().st_size > 0:
            try:
                tok_payload = json.loads(tok_path.read_text())
                break
            except ValueError:
                pass
        time.sleep(0.5)
    tok_path.unlink(missing_ok=True)

    if not tok_payload:
        print("  [colab-yt] WARNING: timed out waiting for ephemeral YouTube access token — skipping upload", flush=True)
    elif tok_payload.get("error"):
        print(f"  [colab-yt] WARNING: YouTube token mint failed ({tok_payload['error']}) — skipping upload", flush=True)
    else:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        creds = Credentials(token=tok_payload["access_token"])
        del tok_payload
        svc = build("youtube", "v3", credentials=creds, cache_discovery=False)

        if yt_spec.get("mode") == "verify_only":
            resp = svc.channels().list(part="id,snippet", mine=True).execute()
            items = resp.get("items") or []
            print(
                "COLAB_YOUTUBE_VERIFIED:" + json.dumps({
                    "ok": bool(items),
                    "channel_count": len(items),
                    "channel_id": items[0]["id"] if items else "",
                }),
                flush=True,
            )
        else:
            print(f"  [colab-yt] uploading {final_mp4.name} directly from Colab to YouTube …", flush=True)
            media = MediaFileUpload(str(final_mp4), chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
            req = svc.videos().insert(
                part="snippet,status",
                body={"snippet": yt_spec["snippet"], "status": yt_spec["status"]},
                media_body=media,
            )
            resp, last_pct = None, -1
            while resp is None:
                prog, resp = req.next_chunk()
                if prog:
                    pct = int(prog.progress() * 100)
                    if pct >= last_pct + 20:
                        print(f"  [colab-yt] upload … {pct}%", flush=True)
                        last_pct = pct
            vid = resp["id"]
            posted_rec = {
                "id": vid,
                "url": f"https://youtu.be/{vid}",
                "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "privacy": yt_spec["status"]["privacyStatus"],
            }
            # Persist video id to host IMMEDIATELY before thumbnail/readback can throw!
            print("COLAB_YOUTUBE_UPLOADED:" + json.dumps(posted_rec), flush=True)

            cov_in = WORK / "inputs" / "cover.png"
            if cov_in.is_file():
                try:
                    thumb_path = cov_in
                    if cov_in.stat().st_size > 2 * 1024 * 1024:
                        from PIL import Image
                        im = Image.open(cov_in).convert("RGB")
                        jpg = Path(tempfile.gettempdir()) / "yt_thumb.jpg"
                        for q in (92, 85, 78, 70, 60):
                            im.save(jpg, "JPEG", quality=q, optimize=True)
                            if jpg.stat().st_size <= 2 * 1024 * 1024:
                                break
                        thumb_path = jpg
                    svc.thumbnails().set(
                        videoId=vid, media_body=MediaFileUpload(str(thumb_path))
                    ).execute()
                except Exception as exc_th:
                    print(f"  [colab-yt] WARNING: thumbnail not set ({type(exc_th).__name__}: {exc_th})", flush=True)

            try:
                rb = svc.videos().list(part="status", id=vid).execute()
                rb_items = rb.get("items") or []
                if rb_items:
                    got_priv = (rb_items[0].get("status") or {}).get("privacyStatus")
                    if got_priv:
                        posted_rec["privacy"] = got_priv
            except Exception:
                pass
            print(f"  [colab-yt] published -> https://youtu.be/{vid} (privacy={posted_rec['privacy']})", flush=True)
            print("COLAB_YOUTUBE_DONE:" + json.dumps(posted_rec), flush=True)
"""

PUBLIC_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]
REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"

_ACTIVE_SESSIONS: list[tuple[dict, str]] = []


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def ccfg(cfg: dict | None = None) -> dict:
    """Normalised ``colab`` configuration block with environment overrides."""
    raw = dict(((cfg or {}).get("colab") or {}))
    env_on = os.environ.get("BRIEFING_COLAB")
    if env_on is not None:
        enabled = env_on.strip().lower() not in ("0", "false", "no", "off")
    else:
        enabled = bool(raw.get("enabled", True))
    env_lg = os.environ.get("BRIEFING_LOCAL_GPU")
    if env_lg is not None:
        local_gpu = env_lg.strip().lower() not in ("0", "false", "no", "off")
    else:
        local_gpu = bool(raw.get("local_gpu", True))
    env_fl = os.environ.get("BRIEFING_COLAB_FALLBACK_LOCAL")
    if env_fl is not None:
        fallback_local = env_fl.strip().lower() not in ("0", "false", "no", "off")
    elif "fallback_local" in raw:
        fallback_local = bool(raw.get("fallback_local"))
    else:
        fallback_local = local_gpu
    env_asm = os.environ.get("BRIEFING_COLAB_ASSEMBLE")
    if env_asm is not None:
        assemble = env_asm.strip().lower() not in ("0", "false", "no", "off")
    else:
        assemble = bool(raw.get("assemble", not local_gpu))
    env_yt = os.environ.get("BRIEFING_COLAB_YOUTUBE")
    if env_yt is not None:
        youtube_upload = env_yt.strip().lower() not in ("0", "false", "no", "off")
    else:
        youtube_upload = bool(raw.get("youtube_upload", assemble))
    gpu = os.environ.get("BRIEFING_COLAB_GPU") or raw.get("gpu", "A100")
    return {
        "enabled": enabled,
        "local_gpu": local_gpu,
        "assemble": assemble,
        "youtube_upload": youtube_upload,
        "cli": Path(raw.get("cli", "~/.local/bin/colab")).expanduser(),
        "cli_python": Path(
            raw.get("cli_python", "~/.local/share/colab-cli/bin/python")
        ).expanduser(),
        "adc_file": Path(
            raw.get("adc_file", "~/.config/alpaca/colab/adc.json")
        ).expanduser(),
        "state_file": Path(
            raw.get("state_file", "~/.config/alpaca/colab/sessions.json")
        ).expanduser(),
        "gpu": str(gpu).strip().upper(),
        "fallback_gpus": [
            str(g).strip().upper() for g in raw.get("fallback_gpus", []) if g
        ],
        "high_mem": bool(raw.get("high_mem", True)),
        "alloc_retries": max(1, int(raw.get("alloc_retries", 1))),
        "alloc_retry_delay_s": max(0, int(raw.get("alloc_retry_delay_s", 45))),
        "fallback_local": fallback_local,
        "exec_timeout_s": int(raw.get("exec_timeout_s", 14400)),
    }


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _write_private_json(path: Path, payload: dict) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _colab_env(cc: dict) -> dict[str, str]:
    env = dict(os.environ)
    env["GOOGLE_APPLICATION_CREDENTIALS"] = str(cc["adc_file"])
    env["CLOUDSDK_CONFIG"] = str(cc["adc_file"].parent / "gcloud")
    # When local GPU fallback is active, fail over quickly (~30s/shape); when the
    # local GPU is retired, wait a bit more patiently for Colab pool capacity.
    if cc.get("fallback_local", True):
        env.setdefault("COLAB_CLI_ASSIGN_RETRIES", "1")
        env.setdefault("COLAB_CLI_RETRY_BACKOFF", "5")
    else:
        env.setdefault("COLAB_CLI_ASSIGN_RETRIES", "2")
        env.setdefault("COLAB_CLI_RETRY_BACKOFF", "10")
    return env


def _run_colab(
    cc: dict,
    args: list[str],
    *,
    timeout: float | None = 300,
    stream: bool = False,
    check: bool = True,
    on_line: Callable[[str], None] | None = None,
) -> subprocess.CompletedProcess:
    """Invoke ``colab --config <state_file> --auth=adc <args...>``."""
    _ensure_private_dir(cc["state_file"].parent)
    cmd = [
        str(cc["cli"]),
        "--config",
        str(cc["state_file"]),
        "--auth=adc",
        *args,
    ]
    if stream:
        proc = subprocess.Popen(
            cmd,
            env=_colab_env(cc),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        fatal_seen_at: list[float] = []
        hook_errors: list[BaseException] = []
        tail_lines: list[str] = []

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                stripped = line.rstrip("\r\n")
                if stripped.startswith(
                    ("COLAB_ARTIFACT_", "COLAB_READY_FOR_YOUTUBE", "COLAB_YOUTUBE_")
                ):
                    if on_line is not None:
                        try:
                            on_line(stripped)
                        except BaseException as exc:  # noqa: BLE001
                            hook_errors.append(exc)
                    continue
                sys.stdout.write(line)
                sys.stdout.flush()
                tail_lines.append(stripped)
                if len(tail_lines) > 50:
                    del tail_lines[:-50]
                if (
                    "RuntimeError: Connection was lost." in stripped
                    or "TimeoutError: Timeout waiting for" in stripped
                    or "Kernel died before" in stripped
                ) and not fatal_seen_at:
                    fatal_seen_at.append(time.monotonic())

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t0 = time.monotonic()
        killed_hung = False
        while proc.poll() is None:
            now = time.monotonic()
            if timeout is not None and (now - t0) > timeout:
                proc.kill()
                proc.wait()
                raise subprocess.TimeoutExpired(cmd, timeout)
            # google-colab-cli 0.8.1 forgets runtime.stop() on early websocket
            # errors in exec_command(), leaving a non-daemon thread alive after
            # printing the traceback. Reap it after 5s instead of hanging cron.
            if fatal_seen_at and (now - fatal_seen_at[0]) > 5.0:
                proc.kill()
                proc.wait()
                killed_hung = True
                break
            time.sleep(0.25)
        # Wait for _reader to finish any in-flight REST `colab download` triggered
        # by the final `COLAB_ARTIFACT_*` line right before `colab exec` exited.
        t.join(timeout=660.0)
        if hook_errors:
            raise RuntimeError(f"artifact download failed: {hook_errors[0]}") from hook_errors[0]
        rc = 1 if (killed_hung and proc.returncode == 0) else proc.returncode
        completed = subprocess.CompletedProcess(
            cmd, rc, stdout="\n".join(tail_lines), stderr=""
        )
        if check and completed.returncode != 0:
            detail = "\n".join(tail_lines[-10:])
            raise RuntimeError(
                f"colab {' '.join(args[:2])} exited {completed.returncode}: {detail}"
            )
        return completed

    proc = subprocess.run(
        cmd,
        env=_colab_env(cc),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-500:]
        raise RuntimeError(
            f"colab {' '.join(args[:2])} failed (exit {proc.returncode}): {detail}"
        )
    return proc


def _stop_session(cc: dict, session_name: str, log: Callable[[str], None] = print) -> None:
    """Release a Colab session VM safely (idempotent)."""
    try:
        _run_colab(cc, ["stop", "-s", session_name], timeout=90, check=False)
        log(f"  [colab] stopped session {session_name}")
    except Exception as exc:  # noqa: BLE001
        log(f"  [colab] WARNING: stop {session_name} raised {type(exc).__name__}: {exc}")
    finally:
        for item in list(_ACTIVE_SESSIONS):
            if item[1] == session_name:
                _ACTIVE_SESSIONS.remove(item)


def _atexit_cleanup() -> None:
    for cc, session_name in list(_ACTIVE_SESSIONS):
        _stop_session(cc, session_name)


atexit.register(_atexit_cleanup)


def _allocate_session(
    cc: dict, session_name: str, log: Callable[[str], None] = print
) -> str:
    """Provision a Colab GPU VM, trying ``gpu`` (high-mem then standard) then ``fallback_gpus``."""
    gpu_order = [cc["gpu"]] + [
        g for g in cc["fallback_gpus"] if g != cc["gpu"]
    ]
    attempts: list[tuple[str, bool]] = []
    for gpu in gpu_order:
        if cc["high_mem"] and gpu not in ("L4", "G4", "H100"):
            attempts.append((gpu, True))
        # Standard (12.7 GiB RAM) T4 cannot hold LTX-2.3 22B + Gemma 3 12B in host RAM.
        if gpu != "T4":
            attempts.append((gpu, False))

    max_rounds = max(1, int(cc.get("alloc_retries", 1)))
    delay_s = max(0, int(cc.get("alloc_retry_delay_s", 45)))
    last_round_errors: list[str] = []
    for round_idx in range(1, max_rounds + 1):
        round_errors: list[str] = []
        for gpu, hi in attempts:
            args = ["new", "-s", session_name, "--gpu", gpu]
            if hi:
                args.append("--high-mem")
            shape = f"{gpu} (high-mem)" if hi else gpu
            log(f"  [colab] requesting {shape} runtime ({session_name}) …")
            proc = _run_colab(cc, args, timeout=240, check=False)
            if proc.returncode == 0:
                _ACTIVE_SESSIONS.append((cc, session_name))
                log(f"  [colab] allocated {shape} runtime ({session_name})")
                return gpu
            detail = (proc.stderr.strip() or proc.stdout.strip())[-300:]
            round_errors.append(f"{shape}: exit {proc.returncode} ({detail})")
            log(f"  [colab] {shape} unavailable: {detail}")
        last_round_errors = round_errors
        if round_idx < max_rounds:
            log(
                f"  [colab] {'/'.join(gpu_order)} capacity unavailable "
                f"(round {round_idx}/{max_rounds}) — retrying in {delay_s}s …"
            )
            if delay_s > 0:
                time.sleep(delay_s)
    raise RuntimeError("no Colab GPU available — " + "; ".join(last_round_errors))


def _atomic_download(cc: dict, session_name: str, remote_path: str, dest: Path) -> None:
    """Download ``remote_path`` via REST ``colab download`` into ``dest`` atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    part.unlink(missing_ok=True)
    try:
        _run_colab(
            cc,
            ["download", "-s", session_name, remote_path, str(part)],
            timeout=600,
            check=True,
        )
        if not part.exists() or part.stat().st_size == 0:
            raise RuntimeError(f"downloaded empty file from {remote_path}")
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Unified single-exec remote pipeline script
# ---------------------------------------------------------------------------

def _build_remote_batch_script() -> str:
    """One self-contained Python script run in a single ``colab exec`` session.

    Emits ``COLAB_ARTIFACT_TTS:<safe_id>`` and ``COLAB_ARTIFACT_CLIP:<safe_id>``
    markers as each slide completes so the local orchestrator immediately pulls
    artifacts over REST ``/api/contents/`` without disconnecting/reattaching the
    Jupyter kernel WebSocket.
    """
    return f"""
import gc
import importlib.metadata as im
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

def _write_torch_constraints() -> Path:
    lines = []
    for pkg in ("torch", "torchaudio", "torchvision"):
        try:
            lines.append(f"{{pkg}}=={{im.version(pkg)}}")
        except im.PackageNotFoundError:
            pass
    cpath = Path("/content/torch_constraints.txt")
    cpath.write_text("\\n".join(lines) + "\\n")
    return cpath

def _ensure_venv(vdir: Path, pkgs: list[str], req_file: Path | None = None) -> Path:
    py = vdir / "bin" / "python"
    if py.exists():
        return py
    cpath = _write_torch_constraints()
    uv = shutil.which("uv")
    if uv:
        subprocess.run([uv, "venv", "--system-site-packages", str(vdir)], check=True)
    else:
        subprocess.run(
            [sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(vdir)],
            check=True,
        )
    # Use `python3 -m pip --python <venv>/bin/python` rather than `uv pip install`:
    # `pip --python` treats `--system-site-packages` (including Colab's preinstalled
    # `+cuXXX` torch/torchaudio/torchvision wheels) as already satisfied without
    # re-downloading 2.5 GB of PyTorch or failing PyPI local-version lookups.
    cmd = [
        sys.executable, "-m", "pip", "--python", str(py),
        "install", "-q", "--no-input", "-c", str(cpath),
    ]
    if req_file:
        cmd += ["-r", str(req_file)]
    cmd += pkgs
    stop_pip_hb = threading.Event()
    t0_pip = time.time()
    def _pip_hb():
        while not stop_pip_hb.wait(20.0):
            print(f"  [colab-venv] installing into {{vdir.name}} … {{int(time.time() - t0_pip)}}s", flush=True)
    th_pip = threading.Thread(target=_pip_hb, daemon=True)
    th_pip.start()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        stop_pip_hb.set()
    if r.returncode != 0:
        detail = ((r.stdout or "") + "\\n" + (r.stderr or "")).strip()[-1500:]
        raise SystemExit(f"pip install into {{vdir}} failed (exit {{r.returncode}}):\\n{{detail}}")
    return py

def _gate_verdict(s: dict):
    if "gape_rng" not in s:
        return False, -1.0, -1.0, f"unscorable clip (faces={{s.get('faces', 0)}})"
    travel = s["gape_rng"]
    win_min = s.get("gape_win_min", -1.0)
    if travel < 0.035:
        return False, travel, win_min, f"DEAD MOUTH (travel {{travel:.3f}} < 0.035)"
    if win_min < 0.02:
        return False, travel, win_min, f"MID-CLIP FREEZE (window {{win_min:.3f}} < 0.020)"
    return True, travel, win_min, ""

WORK = Path("/content/work")
if WORK.exists():
    shutil.rmtree(WORK)
WORK.mkdir(parents=True)
with tarfile.open("/content/bundle.tar.gz", "r:gz") as tf:
    tf.extractall(WORK, filter="data")

smi = subprocess.run(
    ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
    capture_output=True, text=True,
)
free_gb = shutil.disk_usage("/content").free / (1024 ** 3)
ram_gb = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / (1024 ** 3)
print(
    f"  [colab-vm] GPU: {{smi.stdout.strip() or 'unknown'}} | "
    f"RAM: {{ram_gb:.1f}} GiB | free disk: {{free_gb:.1f}} GiB",
    flush=True,
)

os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
sys.path.insert(0, str(WORK))

manifest = json.loads((WORK / "inputs" / "jobs.json").read_text())
locked = manifest["locked"]
qc_seeds = int(manifest["qc_seeds"])
jobs = manifest["jobs"]
if any(j["need_clip"] for j in jobs):
    if free_gb < 52.0:
        raise SystemExit(f"insufficient Colab disk ({{free_gb:.1f}} GiB < 52 GiB required)")
    if ram_gb < 45.0:
        raise SystemExit(f"insufficient Colab host RAM ({{ram_gb:.1f}} GiB < 45 GiB required for LTX-2.3 22B)")
out_root = WORK / "out"
out_root.mkdir(parents=True, exist_ok=True)

# --- Phase 1: Qwen3-TTS for uncached audio tracks ---
tts_jobs = [j for j in jobs if j["need_tts"]]
if tts_jobs:
    if shutil.which("sox") is None:
        subprocess.run(["apt-get", "update", "-qq"], check=False)
        subprocess.run(["apt-get", "install", "-y", "-qq", "sox", "libsox-fmt-all"], check=False)
    print("  [colab-tts] creating isolated Qwen3-TTS venv …", flush=True)
    qpy = _ensure_venv(
        Path("/content/qwen_venv"),
        ["qwen-tts==0.1.1", "soundfile", "huggingface_hub[hf_transfer]"],
    )
    tts_env = {{
        **os.environ,
        "QWEN_TTS_PYTHON": str(qpy),
        "HF_HOME": "/content/qwen_hf_cache",
    }}
    host_json = WORK / "briefing" / "host_colab.json"
    for j in tts_jobs:
        sid = j["safe_id"]
        wav = WORK / "inputs" / f"audio_{{sid}}.wav"
        srt = WORK / "inputs" / f"audio_{{sid}}.srt"
        print(f"  [colab-tts] synthesising {{j['id']}} ({{j['lang']}}) …", flush=True)
        stop_tts_hb = threading.Event()
        t0_tts = time.time()
        def _tts_hb(s_id=j["id"], start_t=t0_tts, ev=stop_tts_hb):
            while not ev.wait(20.0):
                print(f"  [colab-tts] {{s_id}}: synthesising … {{int(time.time() - start_t)}}s", flush=True)
        th_tts = threading.Thread(target=_tts_hb, daemon=True)
        th_tts.start()
        try:
            dur_raw = subprocess.check_output(
                [str(qpy), "-c",
                 "import sys; sys.path.insert(0, '/content/work'); from pathlib import Path; "
                 "from briefing.host_narration import synth_host_audio; "
                 "print(synth_host_audio(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), "
                 "sys.argv[4], host_json=Path(sys.argv[5])))",
                 j["line"], str(wav), str(srt), j["lang"], str(host_json)],
                env=tts_env,
                text=True,
            ).strip().splitlines()[-1]
            dur = float(dur_raw)
        finally:
            stop_tts_hb.set()
        shutil.copy2(wav, out_root / wav.name)
        shutil.copy2(srt, out_root / srt.name)
        print(f"  [colab-tts] {{j['id']}} -> {{dur:.2f}}s", flush=True)
        print(f"COLAB_ARTIFACT_TTS:{{sid}}", flush=True)

    shutil.rmtree("/content/qwen_hf_cache", ignore_errors=True)
    gc.collect()

# --- Phase 2: ComfyUI + verified public LTX-2.3 weights ---
clip_jobs = [j for j in jobs if j["need_clip"]]
if clip_jobs:
    COMFY = Path("/content/ComfyUI")
    if not COMFY.exists():
        print("  [colab-comfy] cloning ComfyUI ({COMFYUI_COMMIT[:10]}) …", flush=True)
        subprocess.run(["git", "clone", "--filter=blob:none", "-q", {COMFYUI_REPO!r}, str(COMFY)], check=True)
        subprocess.run(["git", "-C", str(COMFY), "checkout", "-q", {COMFYUI_COMMIT!r}], check=True)

    kj = COMFY / "custom_nodes" / "ComfyUI-KJNodes"
    if not kj.exists():
        print("  [colab-comfy] cloning ComfyUI-KJNodes ({KJNODES_COMMIT[:10]}) …", flush=True)
        subprocess.run(["git", "clone", "--filter=blob:none", "-q", {KJNODES_REPO!r}, str(kj)], check=True)
        subprocess.run(["git", "-C", str(kj), "checkout", "-q", {KJNODES_COMMIT!r}], check=True)

    reqs = []
    for rf in (COMFY / "requirements.txt", kj / "requirements.txt"):
        for ln in rf.read_text().splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            pkg = s.split(";")[0].split("=")[0].split(">")[0].split("<")[0].split("~")[0].strip().lower()
            if pkg in ("torch", "torchvision", "torchaudio", "pyopengl", "comfy-angle", "mss"):
                continue
            reqs.append(s)
    filtered = Path("/content/comfy_reqs.txt")
    filtered.write_text("\\n".join(reqs) + "\\n")

    print("  [colab-comfy] installing ComfyUI runtime dependencies …", flush=True)
    cpy = _ensure_venv(
        Path("/content/comfy_venv"),
        ["soundfile", "imageio", "imageio-ffmpeg", "huggingface_hub[hf_transfer]"],
        req_file=filtered,
    )
    subprocess.run(
        [str(cpy), "-c",
         "import torch, torchaudio, cv2, imageio, imageio_ffmpeg, soundfile; "
         "print('  [colab-comfy] runtime stack OK:', torch.__version__, torchaudio.__version__, 'cv2', cv2.__version__)"],
        check=True,
    )

    WEIGHTS = {LTX_WEIGHTS!r}
    stop_dl_hb = threading.Event()
    def _dl_hb():
        t0 = time.time()
        while not stop_dl_hb.wait(20.0):
            print(f"  [colab-weights] downloading checkpoints … {{int(time.time() - t0)}}s", flush=True)

    th_dl = threading.Thread(target=_dl_hb, daemon=True)
    th_dl.start()
    try:
        dl_code = '''
import os, shutil
from pathlib import Path
from huggingface_hub import hf_hub_download

os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
models_root = Path("/content/ComfyUI/models")
weights = ''' + repr(WEIGHTS) + '''
for repo_id, hf_path, rel_dest, expected_bytes in weights:
    dest = models_root / rel_dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size == expected_bytes:
        continue
    print(f"  [colab-weights] pulling {{dest.name}} ({{expected_bytes / 1e9:.2f}} GB) from {{repo_id}} …", flush=True)
    cached = Path(hf_hub_download(repo_id=repo_id, filename=hf_path, cache_dir="/content/hf_dl_cache"))
    actual = cached.stat().st_size
    if actual != expected_bytes:
        raise RuntimeError(f"size mismatch for {{dest.name}}: got {{actual}}, expected {{expected_bytes}}")
    shutil.move(str(cached.resolve()), str(dest))
    shutil.rmtree("/content/hf_dl_cache", ignore_errors=True)
'''
        subprocess.run([str(cpy), "-u", "-c", dl_code], check=True)
    finally:
        stop_dl_hb.set()

    from briefing import h3 as H3
    cfg = json.loads((WORK / "briefing" / "config.json").read_text())
    stop_srv_hb = threading.Event()
    def _srv_hb():
        t0 = time.time()
        while not stop_srv_hb.wait(20.0):
            print(f"  [colab-comfy] waiting for ComfyUI :8189 … {{int(time.time() - t0)}}s", flush=True)
    th_srv = threading.Thread(target=_srv_hb, daemon=True)
    th_srv.start()
    try:
        srv_ok = H3.ensure_server(cfg)
    finally:
        stop_srv_hb.set()
    if not srv_ok:
        raise SystemExit("ComfyUI :8189 failed to start on Colab VM")
    print("  [colab-comfy] ComfyUI :8189 ready", flush=True)

    # --- Phase 3: Render each clip + YuNet lip-sync QC + emit artifact signal ---
    kf = WORK / "inputs" / manifest.get("keyframe_name", "day_keyframe.png")
    cvenv_py = str(cpy)
    for idx, job in enumerate(clip_jobs, 1):
        sid = job["safe_id"]
        print(f"  [colab-ltx] clip {{idx}}/{{len(clip_jobs)}}: {{job['id']}} ({{job['lang']}}) …", flush=True)
        wav = WORK / "inputs" / f"audio_{{sid}}.wav"
        outdir = out_root / sid
        outdir.mkdir(parents=True, exist_ok=True)
        mp4 = outdir / "ltx_ia2v.mp4"

        secs = float(subprocess.check_output(
            [cvenv_py, "-c",
             "import soundfile as sf, sys; x, sr = sf.read(sys.argv[1]); print(len(x)/sr)",
             str(wav)],
            text=True,
        ).strip())
        guides_out = subprocess.check_output(
            [cvenv_py, "-c",
             "import sys; sys.path.insert(0, '/content/work'); from pathlib import Path; "
             "from briefing.ltx_story import guide_frames; "
             "print(','.join(str(f) for f in guide_frames(Path(sys.argv[1]))))",
             str(wav)],
            text=True,
        ).strip()

        best_rank, best_travel, best_win, best_bytes, best_seed = (-1.0, -1.0), -1.0, -1.0, None, locked["seed"]
        seeds = [int(locked["seed"]) + i for i in range(qc_seeds)]
        passed = False

        for seed in seeds:
            mp4.unlink(missing_ok=True)
            stop_hb = threading.Event()
            t0 = time.time()
            def _hb(s_id=job["id"], s_val=seed, start_t=t0, ev=stop_hb):
                while not ev.wait(20.0):
                    print(f"  [colab-ltx] {{s_id}} (seed {{s_val}}): sampling … {{int(time.time() - start_t)}}s", flush=True)
            th = threading.Thread(target=_hb, daemon=True)
            th.start()
            try:
                r = subprocess.run(
                    [cvenv_py, "-u", "-m", "briefing.ltx_ia2v_probe",
                     "--image", str(kf), "--audio", str(wav),
                     "--seconds", f"{{secs:.2f}}",
                     "--width", str(locked["width"]), "--height", str(locked["height"]),
                     "--seed", str(seed),
                     "--img-strength", str(locked["img_strength"]),
                     "--id-lora", str(locked["id_lora"]),
                     "--img-compression", str(locked["img_compression"]),
                     "--nag-scale", str(locked["nag_scale"]),
                     "--guides", guides_out, "--guide-strength", str(locked["guide_strength"]),
                     "--omni-lora", str(locked.get("omni_lora", 0.0)),
                     "--prompt", job["prompt"], "--out", str(outdir)],
                    cwd=str(WORK), capture_output=True, text=True,
                )
            finally:
                stop_hb.set()
            if r.returncode != 0 or not mp4.exists():
                tail = (r.stdout.strip() or r.stderr.strip())[-400:]
                raise SystemExit(f"ltx_ia2v_probe failed for {{job['id']}} (exit {{r.returncode}}): {{tail}}")

            sc_raw = subprocess.check_output(
                [cvenv_py, "-c",
                 "import json, sys; sys.path.insert(0, '/content/work'); from pathlib import Path; "
                 "from briefing.h3_lipsync_score import score; "
                 "print(json.dumps(score(Path(sys.argv[1]), Path(sys.argv[2]))))",
                 str(mp4), str(wav)],
                text=True,
            ).strip().splitlines()[-1]
            ok, travel, win_min, why = _gate_verdict(json.loads(sc_raw))
            if ok:
                (outdir / "qc.json").write_text(json.dumps({{
                    "ok": True, "travel": travel, "win_min": win_min,
                    "seed": seed, "best_effort": False,
                }}))
                print(f"  [colab-ltx] {{job['id']}}: QC ok (seed={{seed}}, travel={{travel:.3f}}, win={{win_min:.3f}})", flush=True)
                passed = True
                break
            rank = (win_min, travel)
            if rank > best_rank:
                best_rank, best_travel, best_win, best_seed = rank, travel, win_min, seed
                best_bytes = mp4.read_bytes()
            print(f"  [colab-ltx] {{job['id']}}: {{why}} (seed={{seed}})", flush=True)

        if not passed:
            if best_bytes is not None:
                mp4.write_bytes(best_bytes)
            (outdir / "qc.json").write_text(json.dumps({{
                "ok": False, "travel": best_travel, "win_min": best_win,
                "seed": best_seed, "best_effort": True,
            }}))
            print(f"  [colab-ltx] WARNING: {{job['id']}} shipped best-effort seed={{best_seed}} (travel={{best_travel:.3f}})", flush=True)

        print(f"COLAB_ARTIFACT_CLIP:{{sid}}", flush=True)
        try:
            import urllib.request as _ufree
            _ufree.urlopen(
                _ufree.Request(
                    "http://127.0.0.1:8189/free",
                    data=b'{{"unload_models":false,"free_memory":true}}',
                    headers={{"Content-Type": "application/json"}},
                ),
                timeout=10,
            ).read()
        except Exception:
            pass

# --- Phase 4: RealESRGAN x2 GPU supersampling to host_pip canvas ---
upscale_jobs = [j for j in jobs if j.get("need_upscale")]
if upscale_jobs:
    if clip_jobs:
        from briefing import h3 as H3
        cfg_c = json.loads((WORK / "briefing" / "config.json").read_text())
        H3.stop_server(cfg_c)
        gc.collect()
    upy = Path("/content/comfy_venv/bin/python")
    if not upy.exists():
        print("  [colab-upscale] creating isolated RealESRGAN venv …", flush=True)
        upy = _ensure_venv(
            Path("/content/esrgan_venv"),
            ["spandrel", "imageio-ffmpeg"],
        )
    esr_path = Path("/content/RealESRGAN_x2plus.pth")
    if not (esr_path.exists() and esr_path.stat().st_size == {REALESRGAN_BYTES}):
        print("  [colab-upscale] pulling RealESRGAN_x2plus.pth (67.1 MB) …", flush=True)
        import urllib.request as _ureq
        tmp_esr = Path("/content/RealESRGAN_x2plus.pth.part")
        _ureq.urlretrieve({REALESRGAN_URL!r}, str(tmp_esr))
        actual_esr = tmp_esr.stat().st_size
        if actual_esr != {REALESRGAN_BYTES}:
            raise SystemExit(
                f"RealESRGAN size mismatch: got {{actual_esr}}, expected {REALESRGAN_BYTES}"
            )
        os.replace(tmp_esr, esr_path)

    esr_runner = WORK / "run_esrgan.py"
    esr_runner.write_text({_ESRGAN_RUNNER_SRC!r})
    p_esr = subprocess.Popen(
        [str(upy), "-u", str(esr_runner)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert p_esr.stdout is not None
    for ln_esr in p_esr.stdout:
        print(ln_esr, end="", flush=True)
    if p_esr.wait() != 0:
        raise SystemExit(f"RealESRGAN runner exited {{p_esr.returncode}}")

# --- Phase 5 & 6: HyperFrames slide assembly + direct YouTube upload ---
if manifest.get("assembly"):
    asm = manifest["assembly"]
    apt_pkgs = [
        "ffmpeg", "fonts-noto-color-emoji", "fonts-dejavu-core", "fonts-noto-cjk",
        "libnss3", "libnspr4", "libdrm2", "libxkbcommon0", "libxcomposite1",
        "libxdamage1", "libxfixes3", "libxrandr2", "libgbm1", "libpango-1.0-0",
        "libcairo2",
    ]
    for pair in (
        ("libasound2t64", "libasound2"),
        ("libatk1.0-0t64", "libatk1.0-0"),
        ("libatk-bridge2.0-0t64", "libatk-bridge2.0-0"),
        ("libcups2t64", "libcups2"),
    ):
        for cand in pair:
            if subprocess.run(["apt-cache", "show", cand], capture_output=True).returncode == 0:
                apt_pkgs.append(cand)
                break
    print("  [colab-hf] ensuring system fonts, ffmpeg, and Chrome dependencies …", flush=True)
    subprocess.run(["apt-get", "update", "-qq"], check=False)
    subprocess.run(
        ["apt-get", "install", "-y", "-qq", *apt_pkgs],
        env={{**os.environ, "DEBIAN_FRONTEND": "noninteractive"}},
        check=False,
    )
    subprocess.run(["fc-cache", "-f"], check=False)

    need_node = shutil.which("node") is None or shutil.which("npm") is None
    if not need_node:
        try:
            nv = subprocess.check_output(["node", "-v"], text=True).strip().lstrip("v")
            need_node = int(nv.split(".")[0]) < 20
        except Exception:
            need_node = True
    if need_node:
        print("  [colab-hf] installing Node.js 22 LTS …", flush=True)
        subprocess.run(
            "curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y -qq nodejs",
            shell=True,
            env={{**os.environ, "DEBIAN_FRONTEND": "noninteractive"}},
            check=True,
        )

    hf_dir = Path("/content/hf_work")
    (hf_dir / "assets").mkdir(parents=True, exist_ok=True)
    hf_ver = asm.get("hyperframes_version", "0.7.65")
    (hf_dir / "package.json").write_text(json.dumps({{
        "name": "alpaca-briefing",
        "private": True,
        "type": "module",
        "scripts": {{"render": "./node_modules/.bin/hyperframes render"}},
    }}, indent=2))
    (hf_dir / "hyperframes.json").write_text(json.dumps({{
        "$schema": "https://hyperframes.heygen.com/schema/hyperframes.json",
        "registry": "https://raw.githubusercontent.com/heygen-com/hyperframes/main/registry",
        "paths": {{"blocks": "compositions", "components": "compositions/components", "assets": "assets"}},
        "media": {{"autoProxy": True}},
    }}, indent=2))
    hf_bin = hf_dir / "node_modules" / ".bin" / "hyperframes"
    if not hf_bin.exists():
        print(f"  [colab-hf] installing hyperframes@{{hf_ver}} + headless Chrome …", flush=True)
        stop_hf_hb = threading.Event()
        t0_hfi = time.time()
        def _hfi_hb(start_t=t0_hfi, ev=stop_hf_hb):
            while not ev.wait(20.0):
                print(f"  [colab-hf] installing HyperFrames/Chrome … {{int(time.time() - start_t)}}s", flush=True)
        threading.Thread(target=_hfi_hb, daemon=True).start()
        try:
            subprocess.run(
                ["npm", "install", "--no-save", "--no-audit", "--no-fund", f"hyperframes@{{hf_ver}}"],
                cwd=str(hf_dir), stdin=subprocess.DEVNULL,
                env={{**os.environ, "CI": "1", "NO_COLOR": "1"}},
                capture_output=True, text=True, check=True,
            )
            subprocess.run(
                [str(hf_bin), "browser", "ensure"],
                cwd=str(hf_dir), stdin=subprocess.DEVNULL,
                env={{**os.environ, "CI": "1", "NO_COLOR": "1"}},
                capture_output=True, text=True, check=True,
            )
        finally:
            stop_hf_hb.set()

    apy = _ensure_venv(
        Path("/content/assemble_venv"),
        ["pillow", "soundfile", "imageio-ffmpeg", "google-auth", "google-api-python-client"],
    )
    asm_runner = WORK / "run_assemble.py"
    asm_runner.write_text({_ASSEMBLE_RUNNER_SRC!r})
    p_asm = subprocess.Popen(
        [str(apy), "-u", str(asm_runner)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert p_asm.stdout is not None
    for ln_asm in p_asm.stdout:
        print(ln_asm, end="", flush=True)
    if p_asm.wait() != 0:
        raise SystemExit(f"HyperFrames assembly runner exited {{p_asm.returncode}}")
"""


# ---------------------------------------------------------------------------
# Batch pre-warmer hooked into briefing/generate.py
# ---------------------------------------------------------------------------

def prewarm_host_clips(
    *,
    scenes: list[dict],
    decks: dict[str, dict],
    langs: list[str],
    desk_dg: dict | None,
    tmp: Path,
    cfg: dict,
    day_kf: Path,
    hostj: dict,
    host_path: Path,
    host_tag: str,
    safe_fn: Callable[[str], str],
    resume: bool = True,
    log: Callable[[str], None] = print,
    assembly_spec: dict | None = None,
    out_result: dict | None = None,
) -> bool:
    """Batch-render uncached host WAVs + LTX-2.3 clips (and optionally assemble
    HyperFrames + upload directly to YouTube) on Google Colab."""
    from . import host_briefing as HB

    cc = ccfg(cfg)
    if not cc["enabled"]:
        return True
    if HB.audio_mode() != "pinned":
        log("  [colab] audio_mode != 'pinned' — skipping Colab offload")
        return False

    slide_syms = [sc["symbol"] for sc in scenes]
    if desk_dg:
        slide_syms.append("DESK")

    hp = dict(((cfg or {}).get("host_pip") or {}))
    raw_canvas = hp.get("canvas")
    canvas = (
        [int(raw_canvas[0]), int(raw_canvas[1])]
        if isinstance(raw_canvas, (list, tuple)) and len(raw_canvas) >= 2
        else None
    )
    full_assemble = assembly_spec is not None
    upscale_on_colab = bool(canvas) and (
        full_assemble
        or not cc["local_gpu"]
        or str(hp.get("upscaler", "vsr")).lower() == "esrgan"
        or bool(((cfg or {}).get("colab") or {}).get("upscale", False))
    )

    def _collect_jobs() -> list[dict]:
        pending: list[dict] = []
        for sym in slide_syms:
            is_desk = sym == "DESK"
            base_sym = "DESK" if is_desk else safe_fn(sym)
            for lang in langs:
                beat = (decks.get(lang) or {}).get(sym)
                if beat is None:
                    continue
                sfx = "" if lang == "en" else "_zh"
                safe_id = f"{base_sym}{sfx}"
                wav = tmp / f"audio_{safe_id}.wav"
                srt = tmp / f"audio_{safe_id}.srt"
                tmeta = wav.with_suffix(".meta.json")
                tkey = HB._sha(lang, beat["line"], HB.tts_version(lang), host_tag)
                tts_cached = bool(
                    resume and wav.exists() and srt.exists() and HB.cache_ok(tmeta, tkey)
                )

                outdir = tmp / f"host_{safe_id}"
                prompt = HB.prepare_clip_prompt(beat, outdir, cfg, lang=lang, host=hostj)

                mp4 = outdir / "ltx_ia2v.mp4"
                cmeta = outdir / "ltx_ia2v.meta.json"
                clip_cached = False
                if tts_cached and resume and mp4.exists():
                    ckey = HB._sha(
                        wav,
                        prompt,
                        day_kf,
                        json.dumps(HB.LOCKED, sort_keys=True),
                        (hostj or {}).get("name", ""),
                    )
                    clip_cached = HB.cache_ok(cmeta, ckey)

                up_mp4: Path | None = None
                up_meta: Path | None = None
                upscale_cached = True
                if upscale_on_colab and canvas is not None:
                    cw, ch = canvas
                    up_mp4 = outdir / f"ltx_ia2v_{cw}x{ch}.mp4"
                    up_meta = up_mp4.with_suffix(".meta.json")
                    upscale_cached = False
                    if clip_cached and resume and up_mp4.exists():
                        ukey = HB._sha(mp4, f"{cw}x{ch}", "esrgan-ss-v1")
                        upscale_cached = HB.cache_ok(up_meta, ukey)

                if not full_assemble and tts_cached and clip_cached and upscale_cached:
                    continue
                pending.append(
                    {
                        "id": sym,
                        "safe_id": safe_id,
                        "lang": lang,
                        "line": beat["line"],
                        "prompt": prompt,
                        "need_tts": not tts_cached,
                        "need_clip": not clip_cached,
                        "need_upscale": bool(upscale_on_colab and not upscale_cached),
                        "wav": wav,
                        "srt": srt,
                        "tmeta": tmeta,
                        "tkey": tkey,
                        "outdir": outdir,
                        "mp4": mp4,
                        "cmeta": cmeta,
                        "up_mp4": up_mp4,
                        "up_meta": up_meta,
                    }
                )
        return pending

    jobs = _collect_jobs()
    if not jobs:
        log("  [colab] all host audio + LTX clips already cached locally — 0 units used")
        return True

    if not cc["cli"].is_file():
        msg = f"colab CLI not found at {cc['cli']}"
        if cc["fallback_local"]:
            log(f"  [colab] {msg} — falling back to local GPU")
            return False
        raise SystemExit(f"  [colab] {msg}")

    if not cc["adc_file"].is_file():
        msg = (
            f"no credentials at {cc['adc_file']} "
            "(run `.venv/bin/python -m briefing.colab_worker auth`)"
        )
        if cc["fallback_local"]:
            log(f"  [colab] {msg} — rendering locally")
            return False
        raise SystemExit(f"  [colab] {msg}")

    # Allow fresh-VM resume passes if a Colab session is preempted partway through a batch.
    max_sessions = 2 if cc["fallback_local"] else 3
    last_exc: Exception | None = None
    for attempt in range(1, max_sessions + 1):
        if attempt > 1:
            jobs = _collect_jobs()
            if not jobs:
                return True
            log(
                f"  [colab] resuming {len(jobs)} remaining slide(s) on a fresh Colab VM "
                f"(attempt {attempt}/{max_sessions}) …"
            )

        by_sid = {j["safe_id"]: j for j in jobs}
        session_name = f"alpaca-briefing-{os.getpid()}-{int(time.time()) % 100000}"
        allocated = False
        try:
            _allocate_session(cc, session_name, log=log)
            allocated = True

            with tempfile.TemporaryDirectory(prefix="alpaca_colab_") as stage_raw:
                stage = Path(stage_raw)
                bdir = stage / "briefing"
                (bdir / "assets" / "models").mkdir(parents=True, exist_ok=True)
                (bdir / "__init__.py").write_text("")

                if full_assemble:
                    mods = [
                        p.name
                        for p in sorted((ROOT / "briefing").glob("*.py"))
                        if p.name
                        not in ("__init__.py", "colab_worker.py", "publish_youtube.py", "desk_probe.py")
                    ]
                else:
                    mods = [
                        "voice.py",
                        "host_narration.py",
                        "ltx_story.py",
                        "ltx_ia2v_probe.py",
                        "h3.py",
                        "h3_lipsync_score.py",
                    ]
                for mod in mods:
                    src_mod = ROOT / "briefing" / mod
                    if src_mod.is_file():
                        shutil.copy2(src_mod, bdir / mod)
                shutil.copy2(
                    ROOT / "briefing" / "assets" / "models" / "yunet.onnx",
                    bdir / "assets" / "models" / "yunet.onnx",
                )

                (bdir / "config.json").write_text(
                    json.dumps(
                        {
                            "host": {"host_json": "host_colab.json"},
                            "h3": {
                                "dir": "/content/ComfyUI",
                                "python": "/content/comfy_venv/bin/python",
                                "host": "127.0.0.1",
                                "port": 8189,
                                "start_timeout_s": 360,
                                "gen_timeout_s": 2400,
                            },
                        },
                        indent=1,
                    )
                )

                vcfg = dict((hostj or {}).get("voice") or {})
                host_colab: dict = {"name": (hostj or {}).get("name", ""), "voice": {}}
                if any(j["need_tts"] for j in jobs):
                    ref_rel = vcfg.get("clone_ref")
                    if not ref_rel or not (ROOT / ref_rel).is_file():
                        raise RuntimeError(f"presenter clone_ref missing: {ref_rel}")
                    shutil.copy2(ROOT / ref_rel, bdir / "assets" / "colab_clone_ref.wav")
                    host_colab["voice"] = {
                        "engine": vcfg.get("engine", "qwen3-tts"),
                        "clone_model": vcfg.get(
                            "clone_model", "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
                        ),
                        "clone_ref": "briefing/assets/colab_clone_ref.wav",
                        "clone_ref_text": vcfg.get("clone_ref_text", ""),
                    }
                    if vcfg.get("clone_ref_zh") and (ROOT / vcfg["clone_ref_zh"]).is_file():
                        shutil.copy2(
                            ROOT / vcfg["clone_ref_zh"],
                            bdir / "assets" / "colab_clone_ref_zh.wav",
                        )
                        host_colab["voice"]["clone_ref_zh"] = (
                            "briefing/assets/colab_clone_ref_zh.wav"
                        )
                        host_colab["voice"]["clone_ref_text_zh"] = vcfg.get(
                            "clone_ref_text_zh", ""
                        )
                (bdir / "host_colab.json").write_text(
                    json.dumps(host_colab, ensure_ascii=False, indent=1)
                )

                idir = stage / "inputs"
                idir.mkdir(parents=True, exist_ok=True)
                kf_name = day_kf.name if full_assemble else "day_keyframe.png"
                shutil.copy2(day_kf, idir / kf_name)
                if full_assemble and assembly_spec is not None:
                    d_png = assembly_spec.get("desk_png")
                    if isinstance(d_png, Path) and d_png.is_file():
                        shutil.copy2(d_png, idir / "desk.png")
                    c_png = assembly_spec.get("cover_png")
                    if isinstance(c_png, Path) and c_png.is_file():
                        shutil.copy2(c_png, idir / "cover.png")

                for j in jobs:
                    if not j["need_tts"] and j["wav"].is_file():
                        shutil.copy2(j["wav"], idir / f"audio_{j['safe_id']}.wav")
                        if j["srt"].is_file():
                            shutil.copy2(j["srt"], idir / f"audio_{j['safe_id']}.srt")
                    if not j["need_clip"]:
                        if (
                            full_assemble
                            and not j["need_upscale"]
                            and j["up_mp4"] is not None
                            and j["up_mp4"].is_file()
                        ):
                            shutil.copy2(j["up_mp4"], idir / f"up_{j['safe_id']}.mp4")
                        elif j["mp4"].is_file() and (j["need_upscale"] or full_assemble):
                            shutil.copy2(j["mp4"], idir / f"raw_{j['safe_id']}.mp4")

                serial_jobs = [
                    {
                        "id": j["id"],
                        "safe_id": j["safe_id"],
                        "lang": j["lang"],
                        "line": j["line"],
                        "prompt": j["prompt"],
                        "need_tts": j["need_tts"],
                        "need_clip": j["need_clip"],
                        "need_upscale": j["need_upscale"],
                    }
                    for j in jobs
                ]
                manifest_payload: dict = {
                    "jobs": serial_jobs,
                    "locked": HB.LOCKED,
                    "qc_seeds": HB.QC_SEEDS,
                    "canvas": canvas,
                    "keyframe_name": kf_name,
                }
                if full_assemble and assembly_spec is not None:
                    manifest_payload["assembly"] = assembly_spec["remote"]
                (idir / "jobs.json").write_text(
                    json.dumps(manifest_payload, ensure_ascii=False, indent=1)
                )

                bundle = stage / "bundle.tar.gz"
                with tarfile.open(bundle, "w:gz") as tf:
                    tf.add(bdir, arcname="briefing")
                    tf.add(idir, arcname="inputs")

                log(
                    f"  [colab] uploading job bundle ({bundle.stat().st_size / 1e6:.2f} MB, "
                    f"{len(jobs)} slide(s)) …"
                )
                _run_colab(
                    cc,
                    ["upload", "-s", session_name, str(bundle), "/content/bundle.tar.gz"],
                    timeout=300,
                )

                def _handle_artifact_line(marker: str) -> None:
                    if marker.startswith("COLAB_ARTIFACT_TTS:"):
                        sid = marker.split(":", 1)[1].strip()
                        j = by_sid[sid]
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/audio_{sid}.wav",
                            j["wav"],
                        )
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/audio_{sid}.srt",
                            j["srt"],
                        )
                        HB.cache_write(j["tmeta"], j["tkey"], via="colab")
                        log(f"  [colab] cached TTS audio_{sid}.wav")
                    elif marker.startswith("COLAB_ARTIFACT_CLIP:"):
                        sid = marker.split(":", 1)[1].strip()
                        j = by_sid[sid]
                        qc_local = stage / f"qc_{sid}.json"
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/{sid}/qc.json",
                            qc_local,
                        )
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/{sid}/ltx_ia2v.mp4",
                            j["mp4"],
                        )
                        qc = json.loads(qc_local.read_text())
                        ckey = HB._sha(
                            j["wav"],
                            j["prompt"],
                            day_kf,
                            json.dumps(HB.LOCKED, sort_keys=True),
                            (hostj or {}).get("name", ""),
                        )
                        extra = {
                            "travel": qc.get("travel", -1.0),
                            "win_min": qc.get("win_min", -1.0),
                            "seed": qc.get("seed", HB.LOCKED["seed"]),
                            "via": "colab",
                        }
                        if qc.get("best_effort"):
                            extra["best_effort"] = True
                        HB.cache_write(j["cmeta"], ckey, **extra)
                        log(
                            f"  [colab] cached {sid}: "
                            f"{j['mp4'].stat().st_size / 1e6:.2f} MB "
                            f"(seed={extra['seed']}, travel={extra['travel']:.3f})"
                        )
                    elif marker.startswith("COLAB_ARTIFACT_UPSCALE:"):
                        sid = marker.split(":", 1)[1].strip()
                        j = by_sid[sid]
                        assert canvas is not None and j["up_mp4"] is not None and j["up_meta"] is not None
                        cw, ch = canvas
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/{sid}/ltx_ia2v_{cw}x{ch}.mp4",
                            j["up_mp4"],
                        )
                        ukey = HB._sha(j["mp4"], f"{cw}x{ch}", "esrgan-ss-v1")
                        HB.cache_write(j["up_meta"], ukey, via="colab")
                        log(
                            f"  [colab] cached upscale {sid} ({cw}x{ch}): "
                            f"{j['up_mp4'].stat().st_size / 1e6:.2f} MB"
                        )
                    elif marker == "COLAB_ARTIFACT_ASSEMBLED":
                        assert assembly_spec is not None
                        stem_name = assembly_spec["remote"]["stem"]
                        final_dest: Path = assembly_spec["final_mp4"]
                        meta_local = stage / "assembled_meta.json"
                        _atomic_download(
                            cc,
                            session_name,
                            f"/content/work/out/{stem_name}.mp4",
                            final_dest,
                        )
                        _atomic_download(
                            cc,
                            session_name,
                            "/content/work/out/assembled_meta.json",
                            meta_local,
                        )
                        if out_result is not None:
                            out_result["assembled"] = json.loads(meta_local.read_text())
                        log(
                            f"  [colab] downloaded final {final_dest.name} "
                            f"({final_dest.stat().st_size / 1e6:.2f} MB)"
                        )
                    elif marker == "COLAB_READY_FOR_YOUTUBE":
                        assert assembly_spec is not None
                        mint_fn = assembly_spec.get("mint_token_fn")
                        try:
                            tok_payload = mint_fn() if callable(mint_fn) else {"error": "no token minter"}
                        except Exception as exc_tok:  # noqa: BLE001
                            tok_payload = {"error": f"{type(exc_tok).__name__}: {exc_tok}"}
                        # Hard invariant: permanent OAuth secrets must never leave local disk.
                        if "refresh_token" in tok_payload or "client_secret" in tok_payload:
                            raise RuntimeError(
                                "refusing to upload permanent YouTube credentials to Colab"
                            )
                        tok_tmp = stage / "yt_ephemeral_token.json"
                        try:
                            _write_private_json(tok_tmp, tok_payload)
                            _run_colab(
                                cc,
                                [
                                    "upload",
                                    "-s",
                                    session_name,
                                    str(tok_tmp),
                                    "/content/yt_ephemeral_token.json",
                                ],
                                timeout=60,
                            )
                        finally:
                            tok_tmp.unlink(missing_ok=True)
                    elif marker.startswith("COLAB_YOUTUBE_UPLOADED:") or marker.startswith(
                        "COLAB_YOUTUBE_DONE:"
                    ):
                        rec = json.loads(marker.split(":", 1)[1].strip())
                        if out_result is not None:
                            out_result["youtube"] = {"en": rec}
                        if assembly_spec is not None and assembly_spec.get("yt_sidecar"):
                            _write_private_json(
                                Path(assembly_spec["yt_sidecar"]), {"en": rec}
                            )
                    elif marker.startswith("COLAB_YOUTUBE_VERIFIED:"):
                        rec = json.loads(marker.split(":", 1)[1].strip())
                        if out_result is not None:
                            out_result["youtube_verified"] = rec

                batch_script = stage / "remote_batch.py"
                batch_script.write_text(_build_remote_batch_script())
                for exec_try in range(1, 4):
                    t_exec0 = time.monotonic()
                    try:
                        _run_colab(
                            cc,
                            [
                                "exec",
                                "-s",
                                session_name,
                                "--timeout",
                                "600",
                                "-f",
                                str(batch_script),
                            ],
                            timeout=cc["exec_timeout_s"],
                            stream=True,
                            on_line=_handle_artifact_line,
                        )
                        break
                    except Exception as exc_exec:  # noqa: BLE001
                        transient_ws = (
                            (time.monotonic() - t_exec0) < 45.0
                            and (
                                "Connection was lost." in str(exc_exec)
                                or "Timeout waiting for" in str(exc_exec)
                            )
                        )
                        if not transient_ws or exec_try >= 3:
                            raise
                        log(
                            f"  [colab] transient exec WebSocket drop on {session_name} "
                            f"(try {exec_try}/3) — reconnecting in 5s …"
                        )
                        time.sleep(5.0)

            if full_assemble and assembly_spec is not None:
                final_dest = assembly_spec["final_mp4"]
                if not final_dest.is_file() or (
                    out_result is not None and "assembled" not in out_result
                ):
                    raise RuntimeError(f"missing assembled Colab output {final_dest.name}")
            else:
                missing = [
                    j["safe_id"]
                    for j in jobs
                    if (j["need_tts"] and not j["wav"].is_file())
                    or (j["need_clip"] and not j["mp4"].is_file())
                    or (j["need_upscale"] and (j["up_mp4"] is None or not j["up_mp4"].is_file()))
                ]
                if missing:
                    raise RuntimeError(f"missing expected Colab outputs: {missing}")
            return True
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not allocated:
                # _allocate_session already exhausted all alloc_retries rounds;
                # don't repeat them across max_sessions.
                break
            if attempt < max_sessions:
                log(
                    f"  [colab] WARNING: session {attempt}/{max_sessions} interrupted "
                    f"({type(exc).__name__}: {exc})"
                )
        finally:
            if allocated:
                _stop_session(cc, session_name, log=log)

    assert last_exc is not None
    if cc["fallback_local"]:
        log(
            f"  [colab] WARNING: offload interrupted ({type(last_exc).__name__}: {last_exc}) "
            "— falling back to local GPU for any remaining clips"
        )
        return False
    raise last_exc


def assemble_and_publish_on_colab(
    *,
    scenes: list[dict],
    decks: dict[str, dict],
    langs: list[str],
    desk_payload: dict | None,
    desk_dg: dict | None,
    tmp: Path,
    cfg: dict,
    day_kf: Path,
    hostj: dict,
    host_path: Path,
    host_tag: str,
    date: str,
    stem: str,
    final_mp4: Path,
    cover_png: Path | None,
    yt_spec: dict | None,
    mint_token_fn: Callable[[], dict] | None,
    yt_sidecar: Path | None,
    safe_fn: Callable[[str], str],
    resume: bool = True,
    log: Callable[[str], None] = print,
) -> dict | None:
    """Run the complete English host pipeline (TTS -> LTX-2.3 -> RealESRGAN ->
    HyperFrames assembly + concat/loudnorm -> optional direct YouTube upload via
    just-in-time 1h ephemeral access_token) inside one Google Colab VM session.

    Returns ``{"assembled": {"duration_s": ..., "clips_meta": [...]}, "youtube": ...}``
    on success, or ``None`` when ``fallback_local`` is True and Colab fell back.
    """
    desk_png: Path | None = None
    clean_desk_payload: dict | None = None
    if desk_payload and isinstance(desk_payload.get("image"), dict):
        raw_p = desk_payload["image"].get("path")
        if raw_p and Path(raw_p).is_file():
            desk_png = Path(raw_p)
            clean_desk_payload = {
                **desk_payload,
                "image": {
                    k: v for k, v in desk_payload["image"].items() if k != "path"
                },
            }

    serial_scenes = []
    for sc in scenes:
        sym = sc["symbol"]
        en_beat = (decks.get("en") or {}).get(sym) or {}
        serial_scenes.append(
            {
                "symbol": sym,
                "safe_id": safe_fn(sym),
                "bias": sc.get("bias"),
                "limit": sc.get("limit"),
                "note": sc.get("note", ""),
                "mood": en_beat.get("mood"),
                "director": sc.get("director"),
                "brief": sc.get("brief"),
                **({"desk_hero": sc["desk_hero"]} if sc.get("desk_hero") else {}),
            }
        )

    desk_beat = (decks.get("en") or {}).get("DESK") or {}
    clean_cfg = {
        k: v
        for k, v in (cfg or {}).items()
        if k
        in (
            "width",
            "height",
            "fps",
            "subtitles",
            "subtitle_fontsize",
            "subtitle_margin_v",
            "host_pip",
            "audio_loudness",
            "desk",
        )
    }

    assembly_spec = {
        "final_mp4": final_mp4,
        "desk_png": desk_png,
        "cover_png": cover_png if (cover_png and cover_png.is_file()) else None,
        "mint_token_fn": mint_token_fn,
        "yt_sidecar": yt_sidecar,
        "remote": {
            "date": date,
            "stem": stem,
            "hyperframes_version": (cfg or {}).get("hyperframes_version", "0.7.65"),
            "cfg": clean_cfg,
            "scenes": serial_scenes,
            "desk_dg": desk_dg,
            "desk_payload": clean_desk_payload,
            "desk_line": desk_beat.get("line", ""),
            "desk_mood": desk_beat.get("mood", "calm"),
            "youtube": yt_spec,
        },
    }
    result: dict = {}
    ok = prewarm_host_clips(
        scenes=scenes,
        decks=decks,
        langs=langs,
        desk_dg=desk_dg,
        tmp=tmp,
        cfg=cfg,
        day_kf=day_kf,
        hostj=hostj,
        host_path=host_path,
        host_tag=host_tag,
        safe_fn=safe_fn,
        resume=resume,
        log=log,
        assembly_spec=assembly_spec,
        out_result=result,
    )
    if not ok:
        return None
    return result


# ---------------------------------------------------------------------------
# Operator CLI: isolated OAuth setup, status, smoke test, emergency stop
# ---------------------------------------------------------------------------

def _load_colab_oauth_client_config(cc: dict) -> dict:
    """Read google-colab-cli's bundled Cloud SDK OAuth client config."""
    custom = Path("~/.colab-cli-oauth-config.json").expanduser()
    if custom.is_file():
        return json.loads(custom.read_text())
    try:
        from importlib import resources

        cfg_res = resources.files("colab_cli").joinpath("oauth_config.json")
        if cfg_res.is_file():
            return json.loads(cfg_res.read_text())
    except Exception:  # noqa: BLE001
        pass
    venv_root = cc["cli_python"].expanduser().parent.parent
    site_root = venv_root / "lib"
    for p in site_root.glob("python*/site-packages/colab_cli/oauth_config.json"):
        return json.loads(p.read_text())
    raise FileNotFoundError(
        f"colab_cli/oauth_config.json not found under {site_root}; "
        "verify google-colab-cli is installed"
    )


def _cmd_auth(cc: dict, *, print_url: bool = False, code: str | None = None) -> int:
    """Mint an isolated authorized_user ADC JSON for the primary Colab account."""
    venv_root = cc["cli_python"].expanduser().parent.parent
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        if cc["cli_python"].is_file() and Path(sys.prefix).resolve() != venv_root.resolve():
            cmd = [str(cc["cli_python"]), str(Path(__file__).resolve()), "auth"]
            if print_url:
                cmd.append("--print-url")
            if code:
                cmd += ["--code", code]
            return subprocess.call(cmd)
        raise SystemExit(
            "google_auth_oauthlib missing and colab-cli venv python not found"
        )

    client_config = _load_colab_oauth_client_config(cc)
    pkce_file = cc["adc_file"].parent / ".pkce_pending.json"

    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI

    if print_url and not code:
        auth_url, state = flow.authorization_url(
            prompt="consent", access_type="offline", token_usage="remote"
        )
        _write_private_json(
            pkce_file,
            {
                "code_verifier": getattr(flow, "code_verifier", None),
                "state": state,
                "created_at": time.time(),
            },
        )
        print("\nHave the primary Colab subscriber open this URL in their browser:\n")
        print(f"  {auth_url}\n")
        print("After approving, run:")
        print("  .venv/bin/python -m briefing.colab_worker auth --code '<AUTH_CODE>'\n")
        return 0

    if code:
        if pkce_file.is_file():
            pending = json.loads(pkce_file.read_text())
            if pending.get("code_verifier"):
                flow.code_verifier = pending["code_verifier"]
        auth_code = code.strip()
    else:
        auth_url, _ = flow.authorization_url(
            prompt="consent", access_type="offline", token_usage="remote"
        )
        print("\nHave the primary Colab subscriber open this URL in any browser:\n")
        print(f"  {auth_url}\n")
        print("Google will display a one-time authorization code after approval.")
        auth_code = input("Enter the authorization code: ").strip()

    if not auth_code:
        print("ERROR: empty authorization code", file=sys.stderr)
        return 1

    flow.oauth2session.scope = None
    token = flow.fetch_token(code=auth_code)
    flow.oauth2session.scope = token.get("scope")
    creds = flow.credentials
    if not creds.refresh_token:
        print(
            "ERROR: Google did not return a refresh_token (re-run with prompt=consent).",
            file=sys.stderr,
        )
        return 1

    installed = client_config.get("installed") or client_config.get("web") or {}
    adc_payload = {
        "type": "authorized_user",
        "client_id": creds.client_id or installed.get("client_id"),
        "client_secret": creds.client_secret or installed.get("client_secret"),
        "refresh_token": creds.refresh_token,
    }
    _write_private_json(cc["adc_file"], adc_payload)
    pkce_file.unlink(missing_ok=True)
    print(f"\nSaved isolated Colab credentials -> {cc['adc_file']} (mode 0600)")
    return _cmd_status(cc)


def _cmd_status(cc: dict) -> int:
    if not cc["adc_file"].is_file():
        print(
            f"No Colab credentials at {cc['adc_file']}.\n"
            "Run `.venv/bin/python -m briefing.colab_worker auth` first.",
            file=sys.stderr,
        )
        return 1
    for sub in (["whoami"], ["usage"], ["sessions"]):
        print(f"--- colab {' '.join(sub)} ---")
        proc = _run_colab(cc, sub, timeout=60, check=False)
        out = (proc.stdout or "") + (proc.stderr or "")
        print(out.strip() or "(empty)")
        if proc.returncode != 0 and sub == ["whoami"]:
            return proc.returncode
    return 0


def _cmd_smoke(cc: dict, gpu_override: str | None = None) -> int:
    if gpu_override:
        cc = {**cc, "gpu": gpu_override.upper(), "fallback_gpus": []}
    s_name = f"alpaca-smoke-{os.getpid()}"
    allocated = False
    try:
        gpu = _allocate_session(cc, s_name)
        allocated = True
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
            tf.write(
                "import shutil, subprocess\n"
                "r = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,driver_version', "
                "'--format=csv,noheader'], capture_output=True, text=True)\n"
                "free_gb = shutil.disk_usage('/content').free / (1024**3)\n"
                "print('SMOKE_OK:', r.stdout.strip(), f'disk_free={free_gb:.1f}GiB')\n"
            )
            script = Path(tf.name)
        try:
            _run_colab(
                cc,
                ["exec", "-s", s_name, "--timeout", "120", "-f", str(script)],
                timeout=180,
                stream=True,
            )
        finally:
            script.unlink(missing_ok=True)
        print(f"Smoke test succeeded on {gpu}.")
        return 0
    finally:
        if allocated:
            _stop_session(cc, s_name)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Manage isolated Google Colab GPU offload for daily briefings"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("auth", help="Authorize primary Colab subscriber account")
    p_auth.add_argument(
        "--print-url",
        action="store_true",
        help="Print consent URL and persist PKCE state for --code",
    )
    p_auth.add_argument("--code", help="Exchange one-time authorization code")

    sub.add_parser("status", help="Show Colab identity, compute-unit balance, and sessions")
    sub.add_parser("stop-all", help="Stop all active Colab sessions under this config")

    p_smoke = sub.add_parser("smoke", help="Allocate a GPU VM, run nvidia-smi, and stop")
    p_smoke.add_argument("--gpu", help="Override GPU tier (e.g. A100, L4, T4)")

    args = ap.parse_args(argv)
    cc = ccfg(load_config())

    if args.cmd == "auth":
        return _cmd_auth(cc, print_url=args.print_url, code=args.code)
    if args.cmd == "status":
        return _cmd_status(cc)
    if args.cmd == "stop-all":
        proc = _run_colab(cc, ["stop", "--all"], timeout=120, check=False)
        print(((proc.stdout or "") + (proc.stderr or "")).strip())
        return proc.returncode
    if args.cmd == "smoke":
        return _cmd_smoke(cc, gpu_override=args.gpu)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
