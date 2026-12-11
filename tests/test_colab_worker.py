"""Offline unit tests for briefing/colab_worker.py.

No network, no browser, and no real Colab VMs are touched: every `colab` CLI
invocation is stubbed so tests lock down isolated credential paths, cache-hit
short-circuiting, GPU tier fallback, incremental per-clip persistence,
guaranteed VM teardown on mid-batch failures, and PKCE OAuth exchange.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from briefing import colab_worker as CW
from briefing import host_briefing as HB


def _make_setup(tmp_path: Path, monkeypatch):
    cli = tmp_path / "bin" / "colab"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o755)

    adc = tmp_path / "colab_cfg" / "adc.json"
    state = tmp_path / "colab_cfg" / "sessions.json"

    clone_rel = "briefing/assets/_test_colab_ref.wav"
    clone_abs = CW.ROOT / clone_rel
    clone_abs.parent.mkdir(parents=True, exist_ok=True)
    clone_abs.write_bytes(b"RIFF____WAVEfmt ")

    kf = tmp_path / "day_kf.png"
    kf.write_bytes(b"\x89PNG\r\n\x1a\nkeyframe")

    cfg = {
        "colab": {
            "enabled": True,
            "cli": str(cli),
            "adc_file": str(adc),
            "state_file": str(state),
            "gpu": "A100",
            "fallback_gpus": ["L4"],
            "high_mem": True,
            "fallback_local": True,
        }
    }
    hostj = {
        "name": "Test Host",
        "voice": {
            "engine": "qwen3-tts",
            "clone_model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "clone_ref": clone_rel,
            "clone_ref_text": "hello world",
        },
    }
    monkeypatch.setattr(
        HB, "compose", lambda beat, _cfg, host=None: f"Presenter speaks: {beat['line']}"
    )
    return cli, adc, state, kf, cfg, hostj, clone_abs


def test_ccfg_honors_env_overrides(monkeypatch):
    monkeypatch.setenv("BRIEFING_COLAB", "0")
    monkeypatch.setenv("BRIEFING_COLAB_GPU", "h100")
    cc = CW.ccfg({"colab": {"enabled": True, "gpu": "A100"}})
    assert cc["enabled"] is False
    assert cc["gpu"] == "H100"


def test_prewarm_skips_vm_when_all_clips_cached(tmp_path, monkeypatch):
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beat = {"slide": "OVERVIEW", "line": "Markets edged higher.", "mood": "calm"}
        host_tag = "host2.json:Test Host"

        # Pre-seed valid TTS + prompt + LTX clip caches matching host_briefing keys.
        wav = work_tmp / "audio_OVERVIEW.wav"
        srt = work_tmp / "audio_OVERVIEW.srt"
        wav.write_bytes(b"wav-bytes")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nMarkets edged higher.\n")
        tkey = HB._sha("en", beat["line"], HB.tts_version("en"), host_tag)
        HB.cache_write(wav.with_suffix(".meta.json"), tkey)

        outdir = work_tmp / "host_OVERVIEW"
        prompt = HB.prepare_clip_prompt(beat, outdir, cfg, lang="en", host=hostj)
        mp4 = outdir / "ltx_ia2v.mp4"
        mp4.write_bytes(b"mp4-bytes")
        ckey = HB._sha(
            wav, prompt, kf, json.dumps(HB.LOCKED, sort_keys=True), hostj["name"]
        )
        HB.cache_write(outdir / "ltx_ia2v.meta.json", ckey)

        calls = []
        monkeypatch.setattr(CW, "_run_colab", lambda *a, **kw: calls.append(a))

        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}],
            decks={"en": {"OVERVIEW": beat}},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag=host_tag,
            safe_fn=lambda s: s,
            resume=True,
        )
        assert ok is True
        assert calls == []  # zero Colab calls, even without adc.json present
        assert not adc.exists()
    finally:
        clone_abs.unlink(missing_ok=True)


def test_prewarm_falls_back_cleanly_when_adc_missing(tmp_path, monkeypatch):
    _, _, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beat = {"slide": "OVERVIEW", "line": "Markets edged higher.", "mood": "calm"}
        logs: list[str] = []

        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}],
            decks={"en": {"OVERVIEW": beat}},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag="host2.json:Test Host",
            safe_fn=lambda s: s,
            resume=True,
            log=logs.append,
        )
        assert ok is False
        assert any("no credentials" in ln for ln in logs)
    finally:
        clone_abs.unlink(missing_ok=True)


def test_gpu_fallback_omits_high_mem_on_l4_and_stops_on_mid_batch_error(
    tmp_path, monkeypatch
):
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beats = {
            "OVERVIEW": {"slide": "OVERVIEW", "line": "Slide one.", "mood": "calm"},
            "MSFT": {"slide": "MSFT", "line": "Slide two.", "mood": "steady"},
        }
        host_tag = "host2.json:Test Host"
        recorded: list[list[str]] = []
        exec_calls = 0

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            nonlocal exec_calls
            recorded.append(list(args))
            sub = args[0]
            if sub == "new":
                gpu = args[args.index("--gpu") + 1]
                if gpu == "A100":
                    return subprocess.CompletedProcess(
                        args, 1, stdout="", stderr="400 quota exceeded for A100"
                    )
                assert "--high-mem" not in args  # L4 must omit --high-mem
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "upload":
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "download":
                remote, local = args[3], Path(args[4])
                if remote.endswith(".wav"):
                    local.write_bytes(b"fake-wav-" + remote.encode())
                elif remote.endswith(".srt"):
                    local.write_text("1\n00:00:00,000 --> 00:00:01,000\nLine.\n")
                elif remote.endswith("qc.json"):
                    local.write_text(
                        json.dumps({"ok": True, "travel": 0.061, "win_min": 0.039, "seed": 4242})
                    )
                elif remote.endswith("ltx_ia2v.mp4"):
                    local.write_bytes(b"fake-mp4-bytes-overview")
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "exec":
                assert stream is True
                assert on_line is not None
                exec_calls += 1
                if exec_calls == 1:
                    on_line("COLAB_ARTIFACT_TTS:OVERVIEW")
                    on_line("COLAB_ARTIFACT_TTS:MSFT")
                    on_line("COLAB_ARTIFACT_CLIP:OVERVIEW")
                    raise RuntimeError("VM preempted during MSFT")
                raise RuntimeError("VM preempted again during MSFT")
            if sub == "stop":
                return subprocess.CompletedProcess(args, 0, stdout="stopped", stderr="")
            raise AssertionError(f"unexpected subcommand {args}")

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)

        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}, {"symbol": "MSFT"}],
            decks={"en": beats},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag=host_tag,
            safe_fn=lambda s: s,
            resume=True,
        )
        # Degrades cleanly to local fallback for MSFT after exhausting resume passes
        assert ok is False
        assert exec_calls == 2

        # 1. Each session attempt tried A100 (with --high-mem), then A100 (standard),
        #    then fell back to L4 (without --high-mem).
        new_calls = [c for c in recorded if c[0] == "new"]
        assert len(new_calls) == 6
        for idx in (0, 3):
            assert "--high-mem" in new_calls[idx] and "A100" in new_calls[idx]
            assert "--high-mem" not in new_calls[idx + 1] and "A100" in new_calls[idx + 1]
            assert "--high-mem" not in new_calls[idx + 2] and "L4" in new_calls[idx + 2]

        # 2. Guaranteed teardown: `stop -s <session>` ran in finally for every session!
        stop_calls = [c for c in recorded if c[0] == "stop"]
        assert len(stop_calls) == 2
        assert CW._ACTIVE_SESSIONS == []

        # 3. Incremental persistence: OVERVIEW clip + BOTH WAVs are already cached
        #    with exact host_briefing SHA-1 keys so local fallback only renders MSFT!
        for sym in ("OVERVIEW", "MSFT"):
            wav = work_tmp / f"audio_{sym}.wav"
            tkey = HB._sha("en", beats[sym]["line"], HB.tts_version("en"), host_tag)
            assert wav.is_file()
            assert HB.cache_ok(wav.with_suffix(".meta.json"), tkey)

        ov_mp4 = work_tmp / "host_OVERVIEW" / "ltx_ia2v.mp4"
        ov_prompt = (work_tmp / "host_OVERVIEW" / "prompt.txt").read_text()
        ov_ckey = HB._sha(
            work_tmp / "audio_OVERVIEW.wav",
            ov_prompt,
            kf,
            json.dumps(HB.LOCKED, sort_keys=True),
            hostj["name"],
        )
        assert ov_mp4.is_file()
        assert HB.cache_ok(work_tmp / "host_OVERVIEW" / "ltx_ia2v.meta.json", ov_ckey)
        assert not (work_tmp / "host_MSFT" / "ltx_ia2v.mp4").exists()
    finally:
        clone_abs.unlink(missing_ok=True)


def test_two_step_pkce_auth_writes_mode_0600_adc(tmp_path, monkeypatch):
    adc = tmp_path / "priv" / "adc.json"
    cc = CW.ccfg({"colab": {"adc_file": str(adc), "state_file": str(tmp_path / "s.json")}})

    seen_verifiers: list[str | None] = []

    class FakeFlow:
        def __init__(self):
            self.redirect_uri = None
            self.code_verifier = "pkce-verifier-xyz"
            self.oauth2session = SimpleNamespace(scope=None)
            self.credentials = SimpleNamespace(
                client_id="cid.apps.googleusercontent.com",
                client_secret="csecret",
                refresh_token="rtoken-123",
            )

        def authorization_url(self, **_kw):
            return "https://accounts.google.com/o/oauth2/auth?fake=1", "state-1"

        def fetch_token(self, *, code):
            assert code == "4/auth-code"
            seen_verifiers.append(self.code_verifier)
            return {"scope": CW.PUBLIC_SCOPES}

    import types
    fake_mod = types.ModuleType("google_auth_oauthlib.flow")
    fake_mod.InstalledAppFlow = SimpleNamespace(
        from_client_config=lambda _cfg, _scopes: FakeFlow()
    )
    monkeypatch.setitem(
        __import__("sys").modules, "google_auth_oauthlib", types.ModuleType("google_auth_oauthlib")
    )
    monkeypatch.setitem(__import__("sys").modules, "google_auth_oauthlib.flow", fake_mod)
    monkeypatch.setattr(
        CW,
        "_load_colab_oauth_client_config",
        lambda _cc: {"installed": {"client_id": "cid", "client_secret": "csecret"}},
    )
    monkeypatch.setattr(CW, "_cmd_status", lambda _cc: 0)

    assert CW._cmd_auth(cc, print_url=True) == 0
    pkce_file = adc.parent / ".pkce_pending.json"
    assert pkce_file.is_file()
    assert (pkce_file.stat().st_mode & 0o777) == 0o600

    # Simulate second process with a fresh flow whose default verifier differs
    class SecondFlow(FakeFlow):
        def __init__(self):
            super().__init__()
            self.code_verifier = "different-default-verifier"

    fake_mod.InstalledAppFlow = SimpleNamespace(
        from_client_config=lambda _cfg, _scopes: SecondFlow()
    )
    assert CW._cmd_auth(cc, code="4/auth-code") == 0
    assert seen_verifiers == ["pkce-verifier-xyz"]
    assert not pkce_file.exists()
    assert adc.is_file()
    assert (adc.stat().st_mode & 0o777) == 0o600
    saved = json.loads(adc.read_text())
    assert saved == {
        "type": "authorized_user",
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "csecret",
        "refresh_token": "rtoken-123",
    }


def test_load_oauth_client_config_handles_symlinked_venv_python(tmp_path, monkeypatch):
    # Ensure a custom ~/.colab-cli-oauth-config.json doesn't mask the venv lookup
    monkeypatch.setenv("HOME", str(tmp_path))
    base_py = tmp_path / "base" / "bin" / "python3"
    base_py.parent.mkdir(parents=True)
    base_py.write_text("")

    venv_py = tmp_path / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.symlink_to(base_py)

    oauth_json = (
        tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "colab_cli" / "oauth_config.json"
    )
    oauth_json.parent.mkdir(parents=True)
    oauth_json.write_text(json.dumps({"installed": {"client_id": "symlink-ok"}}))

    cfg = CW._load_colab_oauth_client_config({"cli_python": venv_py})
    assert cfg["installed"]["client_id"] == "symlink-ok"


def test_run_colab_stream_waits_for_final_artifact_hook(tmp_path):
    """Regression test: when `colab exec` prints the final COLAB_ARTIFACT_CLIP:<id>
    and immediately exits, `_run_colab` must wait for `on_line` to finish before
    returning (so TemporaryDirectory cleanup and `colab stop` don't race the download).
    """
    import sys
    import time

    cli = tmp_path / "fake_colab.py"
    cli.write_text(
        f"#!{sys.executable}\n"
        "print('  [colab-ltx] rendering ...', flush=True)\n"
        "print('COLAB_ARTIFACT_CLIP:FINAL', flush=True)\n"
    )
    cli.chmod(0o755)

    cc = CW.ccfg(
        {
            "colab": {
                "cli": str(cli),
                "adc_file": str(tmp_path / "adc.json"),
                "state_file": str(tmp_path / "sessions.json"),
            }
        }
    )
    events: list[str] = []

    def slow_download_hook(marker: str) -> None:
        time.sleep(0.35)
        events.append(marker)

    res = CW._run_colab(
        cc, ["exec", "-s", "s1"], timeout=10, stream=True, on_line=slow_download_hook
    )
    assert res.returncode == 0
    assert events == ["COLAB_ARTIFACT_CLIP:FINAL"]


def test_remote_batch_script_compiles_cleanly():
    src = CW._build_remote_batch_script()
    compile(src, "remote_batch.py", "exec")
    compile(CW._ESRGAN_RUNNER_SRC, "run_esrgan.py", "exec")
    compile(CW._ASSEMBLE_RUNNER_SRC, "run_assemble.py", "exec")
    assert "COLAB_ARTIFACT_TTS:" in src
    assert "COLAB_ARTIFACT_CLIP:" in src
    assert "COLAB_ARTIFACT_ASSEMBLED" in CW._ASSEMBLE_RUNNER_SRC
    assert "COLAB_READY_FOR_YOUTUBE" in CW._ASSEMBLE_RUNNER_SRC
    assert "ram_gb < 45.0" in src


def test_allocate_session_skips_low_ram_standard_t4(tmp_path, monkeypatch):
    cc = CW.ccfg(
        {
            "colab": {
                "gpu": "G4",
                "fallback_gpus": ["T4"],
                "high_mem": True,
                "adc_file": str(tmp_path / "adc.json"),
                "state_file": str(tmp_path / "sessions.json"),
            }
        }
    )
    tried: list[list[str]] = []

    def fake_run(_cc, args, **_kw):
        tried.append(list(args))
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="503 unavailable")

    monkeypatch.setattr(CW, "_run_colab", fake_run)
    try:
        CW._allocate_session(cc, "s-test", log=lambda _m: None)
    except RuntimeError:
        pass
    # G4 is single-shape (no --high-mem); T4 only tries --high-mem (never 12.7 GiB standard T4).
    assert len(tried) == 2
    assert "--gpu" in tried[0] and "G4" in tried[0] and "--high-mem" not in tried[0]
    assert "--gpu" in tried[1] and "T4" in tried[1] and "--high-mem" in tried[1]


def test_retired_local_gpu_streams_esrgan_upscale_and_resumes_on_second_vm(
    tmp_path, monkeypatch
):
    """When `colab.local_gpu` is False:
    1. `fallback_local` is automatically disabled and a mid-batch preemption
       automatically allocates a 2nd Colab VM for ONLY the remaining uncached slide.
    2. `COLAB_ARTIFACT_UPSCALE:<id>` downloads `ltx_ia2v_2560x1408.mp4` and stamps
       an `esrgan-ss-v1` cache key that `HB.upscale_clip` accepts with zero local
       GPU (`_vsr_supersample`) calls.
    """
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        cfg["colab"]["local_gpu"] = False
        cfg["colab"]["fallback_local"] = False
        cfg["host_pip"] = {"canvas": [2560, 1408], "upscaler": "esrgan"}
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beats = {
            "OVERVIEW": {"slide": "OVERVIEW", "line": "Slide one.", "mood": "calm"},
            "MSFT": {"slide": "MSFT", "line": "Slide two.", "mood": "steady"},
        }
        host_tag = "host2.json:Test Host"
        exec_count = 0
        stop_count = 0

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            nonlocal exec_count, stop_count
            sub = args[0]
            if sub in ("new", "upload"):
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "stop":
                stop_count += 1
                return subprocess.CompletedProcess(args, 0, stdout="stopped", stderr="")
            if sub == "download":
                remote, local = args[3], Path(args[4])
                if remote.endswith(".wav"):
                    local.write_bytes(b"fake-wav-" + remote.encode())
                elif remote.endswith(".srt"):
                    local.write_text("1\n00:00:00,000 --> 00:00:01,000\nLine.\n")
                elif remote.endswith("qc.json"):
                    local.write_text(
                        json.dumps({"ok": True, "travel": 0.064, "win_min": 0.052, "seed": 4242})
                    )
                elif remote.endswith("ltx_ia2v_2560x1408.mp4"):
                    local.write_bytes(b"fake-esrgan-2560x1408-" + remote.encode())
                elif remote.endswith("ltx_ia2v.mp4"):
                    local.write_bytes(b"fake-raw-1280x704-" + remote.encode())
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "exec":
                exec_count += 1
                assert on_line is not None
                if exec_count == 1:
                    on_line("COLAB_ARTIFACT_TTS:OVERVIEW")
                    on_line("COLAB_ARTIFACT_TTS:MSFT")
                    on_line("COLAB_ARTIFACT_CLIP:OVERVIEW")
                    on_line("COLAB_ARTIFACT_UPSCALE:OVERVIEW")
                    raise RuntimeError("Colab VM preempted before MSFT clip")
                # Second VM resumes ONLY MSFT clip + upscale!
                on_line("COLAB_ARTIFACT_CLIP:MSFT")
                on_line("COLAB_ARTIFACT_UPSCALE:MSFT")
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            raise AssertionError(f"unexpected subcommand {args}")

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)
        monkeypatch.setattr(HB, "_video_dims", lambda _p: (1280, 704))
        monkeypatch.setattr(
            HB,
            "_vsr_supersample",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("local GPU VSR must never be called when local_gpu=False")
            ),
        )

        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}, {"symbol": "MSFT"}],
            decks={"en": beats},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag=host_tag,
            safe_fn=lambda s: s,
            resume=True,
        )
        assert ok is True
        assert exec_count == 2
        assert stop_count == 2

        for sym in ("OVERVIEW", "MSFT"):
            raw_mp4 = work_tmp / f"host_{sym}" / "ltx_ia2v.mp4"
            up = HB.upscale_clip(raw_mp4, cfg)
            assert up.name == "ltx_ia2v_2560x1408.mp4"
            assert up.read_bytes().startswith(b"fake-esrgan-2560x1408-")
    finally:
        clone_abs.unlink(missing_ok=True)


def test_assemble_and_publish_on_colab_mints_ephemeral_token_only(
    tmp_path, monkeypatch
):
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        cfg["colab"]["local_gpu"] = False
        cfg["colab"]["assemble"] = True
        cfg["colab"]["youtube_upload"] = True
        cfg["host_pip"] = {"canvas": [2560, 1408], "upscaler": "esrgan"}
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        cover = tmp_path / "cover.png"
        cover.write_bytes(b"\x89PNG\r\n\x1a\ncover")
        final_mp4 = tmp_path / "post-market-recap_2026-12-09.mp4"
        yt_sidecar = tmp_path / ".yt_posted.json"
        beat = {"slide": "OVERVIEW", "line": "Markets edged higher.", "mood": "calm"}

        uploaded_tokens: list[dict] = []

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            sub = args[0]
            if sub == "new":
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "upload":
                local_src, remote_dst = Path(args[3]), args[4]
                if remote_dst == "/content/yt_ephemeral_token.json":
                    assert (local_src.stat().st_mode & 0o777) == 0o600
                    uploaded_tokens.append(json.loads(local_src.read_text()))
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "download":
                remote, local = args[3], Path(args[4])
                if remote.endswith(".wav"):
                    local.write_bytes(b"fake-wav")
                elif remote.endswith(".srt"):
                    local.write_text("1\n00:00:00,000 --> 00:00:02,000\nMarkets edged higher.\n")
                elif remote.endswith("qc.json"):
                    local.write_text(
                        json.dumps({"ok": True, "travel": 0.062, "win_min": 0.055, "seed": 4242})
                    )
                elif remote.endswith("ltx_ia2v.mp4"):
                    local.write_bytes(b"fake-raw-mp4")
                elif remote.endswith("post-market-recap_2026-12-09.mp4"):
                    local.write_bytes(b"fake-final-assembled-mp4")
                elif remote.endswith("assembled_meta.json"):
                    local.write_text(
                        json.dumps(
                            {
                                "duration_s": 12.4,
                                "clips_meta": [
                                    {
                                        "symbol": "OVERVIEW",
                                        "clip_file": "clip_OVERVIEW.mp4",
                                        "duration_s": 12.4,
                                        "bias": None,
                                        "mood": "calm",
                                        "headline": "Markets edged higher",
                                    }
                                ],
                            }
                        )
                    )
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "exec":
                assert on_line is not None
                on_line("COLAB_ARTIFACT_TTS:OVERVIEW")
                on_line("COLAB_ARTIFACT_CLIP:OVERVIEW")
                on_line("COLAB_ARTIFACT_ASSEMBLED")
                on_line("COLAB_READY_FOR_YOUTUBE")
                on_line(
                    "COLAB_YOUTUBE_UPLOADED:"
                    + json.dumps(
                        {
                            "id": "dQw4w9WgXcQ",
                            "url": "https://youtu.be/dQw4w9WgXcQ",
                            "posted_at": "2026-12-09T20:30:00+00:00",
                            "privacy": "public",
                        }
                    )
                )
                on_line(
                    "COLAB_YOUTUBE_DONE:"
                    + json.dumps(
                        {
                            "id": "dQw4w9WgXcQ",
                            "url": "https://youtu.be/dQw4w9WgXcQ",
                            "posted_at": "2026-12-09T20:30:00+00:00",
                            "privacy": "public",
                        }
                    )
                )
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "stop":
                return subprocess.CompletedProcess(args, 0, stdout="stopped", stderr="")
            raise AssertionError(f"unexpected subcommand {args}")

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)

        res = CW.assemble_and_publish_on_colab(
            scenes=[{"symbol": "OVERVIEW", "bias": None, "limit": None, "note": "Up."}],
            decks={"en": {"OVERVIEW": beat}},
            langs=["en"],
            desk_payload=None,
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag="host2.json:Test Host",
            date="2026-12-09",
            stem="post-market-recap_2026-12-09",
            final_mp4=final_mp4,
            cover_png=cover,
            yt_spec={"mode": "upload", "snippet": {"title": "Test"}, "status": {"privacyStatus": "public"}},
            mint_token_fn=lambda: {"access_token": "ya29.short-lived-1h-only"},
            yt_sidecar=yt_sidecar,
            safe_fn=lambda s: s,
            resume=True,
        )
        assert res is not None
        assert final_mp4.read_bytes() == b"fake-final-assembled-mp4"
        assert res["assembled"]["duration_s"] == 12.4
        assert res["youtube"]["en"]["id"] == "dQw4w9WgXcQ"
        assert uploaded_tokens == [{"access_token": "ya29.short-lived-1h-only"}]
        assert "refresh_token" not in uploaded_tokens[0]
        assert "client_secret" not in uploaded_tokens[0]
        assert yt_sidecar.is_file()
        assert (yt_sidecar.stat().st_mode & 0o777) == 0o600
        assert json.loads(yt_sidecar.read_text())["en"]["id"] == "dQw4w9WgXcQ"
    finally:
        clone_abs.unlink(missing_ok=True)


def test_refuses_leaking_youtube_refresh_token_to_colab(tmp_path, monkeypatch):
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        cfg["colab"]["local_gpu"] = False
        cfg["colab"]["fallback_local"] = False
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beat = {"slide": "OVERVIEW", "line": "Markets edged higher.", "mood": "calm"}
        token_uploads: list[str] = []

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            sub = args[0]
            if sub == "new":
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "upload":
                if args[4] == "/content/yt_ephemeral_token.json":
                    token_uploads.append(args[4])
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "exec":
                assert on_line is not None
                on_line("COLAB_READY_FOR_YOUTUBE")
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "stop":
                return subprocess.CompletedProcess(args, 0, stdout="stopped", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)
        import pytest

        with pytest.raises(RuntimeError, match="refusing to upload permanent YouTube"):
            CW.assemble_and_publish_on_colab(
                scenes=[{"symbol": "OVERVIEW", "bias": None, "limit": None, "note": "Up."}],
                decks={"en": {"OVERVIEW": beat}},
                langs=["en"],
                desk_payload=None,
                desk_dg=None,
                tmp=work_tmp,
                cfg=cfg,
                day_kf=kf,
                hostj=hostj,
                host_path=tmp_path / "host2.json",
                host_tag="host2.json:Test Host",
                date="2026-12-09",
                stem="post-market-recap_2026-12-09",
                final_mp4=tmp_path / "out.mp4",
                cover_png=None,
                yt_spec={"mode": "verify_only"},
                mint_token_fn=lambda: {
                    "access_token": "ya29.tok",
                    "refresh_token": "1//MUST_NEVER_LEAVE_HOST",
                },
                yt_sidecar=None,
                safe_fn=lambda s: s,
                resume=True,
            )
        assert token_uploads == []
    finally:
        clone_abs.unlink(missing_ok=True)


def test_run_colab_stream_dispatches_all_colab_protocol_markers(tmp_path):
    """Real subprocess streaming test ensuring _run_colab intercepts COLAB_ARTIFACT_*,
    COLAB_READY_FOR_YOUTUBE, and COLAB_YOUTUBE_* markers and forwards them to on_line."""
    fake_cli = tmp_path / "fake_colab"
    fake_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('  [colab-hf] assembled out.mp4', flush=True)\n"
        "print('COLAB_ARTIFACT_ASSEMBLED', flush=True)\n"
        "print('COLAB_READY_FOR_YOUTUBE', flush=True)\n"
        "print('COLAB_YOUTUBE_UPLOADED:{\"id\":\"abc123\"}', flush=True)\n"
        "print('COLAB_YOUTUBE_DONE:{\"id\":\"abc123\",\"privacy\":\"unlisted\"}', flush=True)\n"
        "print('COLAB_YOUTUBE_VERIFIED:{\"ok\":true}', flush=True)\n"
    )
    fake_cli.chmod(0o755)
    cc = {
        "cli": fake_cli,
        "adc_file": tmp_path / "adc.json",
        "state_file": tmp_path / "cli-state.json",
        "fallback_local": False,
    }
    seen: list[str] = []
    res = CW._run_colab(cc, ["exec", "-s", "sess"], stream=True, on_line=seen.append)
    assert res.returncode == 0
    assert seen == [
        "COLAB_ARTIFACT_ASSEMBLED",
        "COLAB_READY_FOR_YOUTUBE",
        'COLAB_YOUTUBE_UPLOADED:{"id":"abc123"}',
        'COLAB_YOUTUBE_DONE:{"id":"abc123","privacy":"unlisted"}',
        'COLAB_YOUTUBE_VERIFIED:{"ok":true}',
    ]


def test_ltx_ia2v_probe_uses_tiled_vae_decode_for_30s_clips():
    """Prevent L4 (23 GB VRAM) OOM on 30s (721-frame) 1280x704 VideoVAE decode."""
    import inspect
    from briefing import ltx_ia2v_probe as LP

    kw = dict(
        img="kf.png",
        aud="a.wav",
        prompt="test",
        width=1280,
        height=704,
        length=721,
        seed=4242,
        prefix="test",
        fps=24,
        seconds=30.0,
        id_lora=0.85,
        distill=0.5,
        img_strength=0.7,
    )
    if "two_stage" in inspect.signature(LP.build).parameters:
        kw["two_stage"] = True
    g = LP.build(**kw)
    assert g["vdec"]["class_type"] == "VAEDecodeTiled"
    assert g["vdec"]["inputs"]["temporal_size"] == 64
    assert g["vdec"]["inputs"]["tile_size"] == 512


def test_prewarm_retries_transient_exec_websocket_drop_on_same_vm(tmp_path, monkeypatch):
    """Initial google-colab-cli `Connection was lost.` on `colab exec` reconnects to
    the same healthy session instead of tearing down the VM and burning max_sessions."""
    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        cfg["colab"]["local_gpu"] = False
        cfg["colab"]["fallback_local"] = False
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        monkeypatch.setattr(CW.time, "sleep", lambda _s: None)
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beat = {"slide": "OVERVIEW", "line": "Slide one.", "mood": "calm"}
        new_calls: list[list[str]] = []
        exec_calls = 0

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            nonlocal exec_calls
            sub = args[0]
            if sub == "new":
                new_calls.append(list(args))
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "upload":
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "download":
                remote, local = args[3], Path(args[4])
                if remote.endswith(".wav"):
                    local.write_bytes(b"wav")
                elif remote.endswith(".srt"):
                    local.write_text("1\n00:00:00,000 --> 00:00:01,000\nLine.\n")
                elif remote.endswith("qc.json"):
                    local.write_text(
                        json.dumps({"ok": True, "travel": 0.06, "win_min": 0.04, "seed": 4242})
                    )
                elif remote.endswith(".mp4"):
                    local.write_bytes(b"mp4")
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "exec":
                exec_calls += 1
                if exec_calls == 1:
                    raise RuntimeError("colab exec -s exited -9: RuntimeError: Connection was lost.")
                assert on_line is not None
                on_line("COLAB_ARTIFACT_TTS:OVERVIEW")
                on_line("COLAB_ARTIFACT_CLIP:OVERVIEW")
                on_line("COLAB_ARTIFACT_UPSCALE:OVERVIEW")
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if sub == "stop":
                return subprocess.CompletedProcess(args, 0, stdout="stopped", stderr="")
            raise AssertionError(args)

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)
        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}],
            decks={"en": {"OVERVIEW": beat}},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag="host2.json:Test Host",
            safe_fn=lambda s: s,
            resume=True,
        )
        assert ok is True
        assert exec_calls == 2
        assert len(new_calls) == 1  # Reused the exact same Colab VM!
    finally:
        clone_abs.unlink(missing_ok=True)


def test_ccfg_decouples_fallback_local_from_local_gpu(monkeypatch):
    for var in (
        "BRIEFING_COLAB",
        "BRIEFING_LOCAL_GPU",
        "BRIEFING_COLAB_FALLBACK_LOCAL",
        "BRIEFING_COLAB_ASSEMBLE",
        "BRIEFING_COLAB_YOUTUBE",
        "BRIEFING_COLAB_GPU",
    ):
        monkeypatch.delenv(var, raising=False)

    cc_omitted = CW.ccfg({"colab": {"enabled": True, "local_gpu": False}})
    assert cc_omitted["local_gpu"] is False
    assert cc_omitted["fallback_local"] is False
    assert cc_omitted["alloc_retries"] == 1
    assert cc_omitted["alloc_retry_delay_s"] == 45

    cc_explicit = CW.ccfg(
        {
            "colab": {
                "enabled": True,
                "local_gpu": False,
                "fallback_local": True,
                "alloc_retries": 4,
                "alloc_retry_delay_s": 30,
            }
        }
    )
    assert cc_explicit["local_gpu"] is False
    assert cc_explicit["fallback_local"] is True
    assert cc_explicit["alloc_retries"] == 4
    assert cc_explicit["alloc_retry_delay_s"] == 30

    monkeypatch.setenv("BRIEFING_COLAB_FALLBACK_LOCAL", "0")
    cc_override = CW.ccfg(
        {
            "colab": {
                "enabled": True,
                "local_gpu": False,
                "fallback_local": True,
                "alloc_retries": 0,
                "alloc_retry_delay_s": -5,
            }
        }
    )
    assert cc_override["fallback_local"] is False
    assert cc_override["alloc_retries"] == 1
    assert cc_override["alloc_retry_delay_s"] == 0


def test_allocate_session_retries_a100_multiple_rounds_and_falls_back_local(
    tmp_path, monkeypatch
):
    for var in (
        "BRIEFING_COLAB",
        "BRIEFING_LOCAL_GPU",
        "BRIEFING_COLAB_FALLBACK_LOCAL",
        "BRIEFING_COLAB_GPU",
    ):
        monkeypatch.delenv(var, raising=False)

    _, adc, _, kf, cfg, hostj, clone_abs = _make_setup(tmp_path, monkeypatch)
    try:
        cfg["colab"].update(
            {
                "gpu": "A100",
                "fallback_gpus": [],
                "high_mem": True,
                "alloc_retries": 3,
                "alloc_retry_delay_s": 0,
                "local_gpu": False,
                "fallback_local": True,
            }
        )
        CW._write_private_json(
            adc,
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
        )
        work_tmp = tmp_path / "work"
        work_tmp.mkdir()
        beat = {"slide": "OVERVIEW", "line": "Markets edged higher.", "mood": "calm"}
        recorded: list[list[str]] = []

        def fake_run_colab(
            cc, args, *, timeout=300, stream=False, check=True, on_line=None
        ):
            recorded.append(list(args))
            assert args[0] == "new"
            return subprocess.CompletedProcess(
                args,
                1,
                stdout="",
                stderr="capacity for this runtime may be temporarily unavailable",
            )

        monkeypatch.setattr(CW, "_run_colab", fake_run_colab)

        ok = CW.prewarm_host_clips(
            scenes=[{"symbol": "OVERVIEW"}],
            decks={"en": {"OVERVIEW": beat}},
            langs=["en"],
            desk_dg=None,
            tmp=work_tmp,
            cfg=cfg,
            day_kf=kf,
            hostj=hostj,
            host_path=tmp_path / "host2.json",
            host_tag="host2.json:Test Host",
            safe_fn=lambda s: s,
            resume=True,
        )
        assert ok is False
        assert len(recorded) == 6
        for idx, call in enumerate(recorded):
            assert call[0] == "new"
            assert call[call.index("--gpu") + 1] == "A100"
            assert "L4" not in call
            if idx % 2 == 0:
                assert "--high-mem" in call
            else:
                assert "--high-mem" not in call
        assert CW._ACTIVE_SESSIONS == []
    finally:
        clone_abs.unlink(missing_ok=True)


def test_allocate_session_falls_back_from_a100_to_h100_without_high_mem(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("BRIEFING_COLAB_GPU", raising=False)
    monkeypatch.setattr(CW, "_ACTIVE_SESSIONS", [])
    cc = CW.ccfg(
        {
            "colab": {
                "gpu": "A100",
                "fallback_gpus": ["H100"],
                "high_mem": True,
                "alloc_retries": 2,
                "alloc_retry_delay_s": 0,
                "adc_file": str(tmp_path / "adc.json"),
                "state_file": str(tmp_path / "sessions.json"),
            }
        }
    )
    tried: list[list[str]] = []
    logs: list[str] = []

    def fake_run(_cc, args, **_kw):
        tried.append(list(args))
        # Fail all of Round 1 (A100 --high-mem, A100, H100) and Round 2's A100
        # attempts, then succeed on Round 2's H100 fallback.
        if len(tried) < 6:
            return subprocess.CompletedProcess(
                args,
                1,
                stdout="",
                stderr="capacity for this runtime may be temporarily unavailable",
            )
        return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

    monkeypatch.setattr(CW, "_run_colab", fake_run)
    gpu = CW._allocate_session(cc, "s-h100", log=logs.append)
    assert gpu == "H100"
    assert len(tried) == 6
    for round_start in (0, 3):
        assert tried[round_start] == [
            "new",
            "-s",
            "s-h100",
            "--gpu",
            "A100",
            "--high-mem",
        ]
        assert tried[round_start + 1] == ["new", "-s", "s-h100", "--gpu", "A100"]
        assert tried[round_start + 2] == ["new", "-s", "s-h100", "--gpu", "H100"]
    assert all("L4" not in call for call in tried)
    assert any("A100/H100 capacity unavailable (round 1/2)" in ln for ln in logs)
    assert any("allocated H100 runtime (s-h100)" in ln for ln in logs)
    assert CW._ACTIVE_SESSIONS == [(cc, "s-h100")]


def test_archive_and_index_preserves_newer_date_on_backfill(tmp_path):
    from briefing.generate import archive_and_index

    out_dir = tmp_path / "media"
    archive_root = tmp_path / "archive"
    out_dir.mkdir()
    archive_root.mkdir()

    newer_dir = archive_root / "2026-12-10" / "video"
    newer_dir.mkdir(parents=True)
    (newer_dir / "post-market-recap_2026-12-10.mp4").write_bytes(b"mp4-10")
    (newer_dir / "post-market-recap_2026-12-10_cover.png").write_bytes(b"png-10")
    (newer_dir / "meta.json").write_text(
        json.dumps(
            {
                "date": "2026-12-10",
                "label": "Post-market recap",
                "renderer": "h3",
                "kind": "video",
                "slot": "video",
                "briefing_file": "post-market-recap_2026-12-10.mp4",
                "cover_file": "post-market-recap_2026-12-10_cover.png",
                "clips": [],
                "generated_at": "2026-12-11T01:40:00+00:00",
            }
        )
    )

    newer_mp4 = out_dir / "post-market-recap_2026-12-10.mp4"
    newer_cover = out_dir / "post-market-recap_2026-12-10_cover.png"
    newer_mp4.write_bytes(b"mp4-10")
    newer_cover.write_bytes(b"png-10")

    backfill_mp4 = out_dir / "post-market-recap_2026-12-09.mp4"
    backfill_cover = out_dir / "post-market-recap_2026-12-09_cover.png"
    backfill_clip = out_dir / "clip_OVERVIEW.mp4"
    backfill_mp4.write_bytes(b"mp4-09")
    backfill_cover.write_bytes(b"png-09")
    backfill_clip.write_bytes(b"clip-09")
    backfill_meta = {
        "date": "2026-12-09",
        "label": "Post-market recap",
        "renderer": "h3",
        "briefing_file": backfill_mp4.name,
        "cover_file": backfill_cover.name,
        "clips": [],
        "generated_at": "2026-12-11T02:10:00+00:00",
    }

    archive_and_index(
        "2026-12-09", backfill_mp4, [backfill_clip], backfill_meta, out_dir, archive_root
    )

    assert newer_mp4.is_file()
    assert newer_cover.is_file()
    assert (archive_root / "2026-12-09" / "video" / "meta.json").is_file()

    history = json.loads((out_dir / "history.json").read_text())
    assert history["current"] == "2026-12-10"
    assert [b["date"] for b in history["briefings"]] == ["2026-12-10", "2026-12-09"]



