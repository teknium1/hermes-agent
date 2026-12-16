"""PCM transport for the private audio seat and desktop development builds.

The worker owns the entire subprocess lifetime. Native streams are optional and
run in a separate process so Pause/Stop can discard queued playback on any OS.
"""

import asyncio
from importlib import import_module
import os
from pathlib import Path
import shutil
import subprocess
import sys


def audio_command(play: bool):
    # Audio helpers must not inherit model credentials or account settings.
    allowed = (
        "PATH HOME USER LANG LC_ALL SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC PATHEXT USERPROFILE APPDATA LOCALAPPDATA TEMP TMP TMPDIR XDG_RUNTIME_DIR PIPEWIRE_REMOTE PULSE_SERVER PULSE_RUNTIME_PATH ALSA_CONFIG_PATH LD_LIBRARY_PATH DYLD_LIBRARY_PATH PYTHONPATH PYTHONHOME PYTHONUTF8 HUD_QA HUD_WINDWALKER_DEV"
    ).split()
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    rate = "24000" if play else "16000"
    if env.get("HUD_QA"):
        # Never fall through to the host microphone from an isolated test.
        runtime = Path(env["HUD_QA"]).resolve().parent / "rx"
        if not (runtime / "pipewire-0").is_socket():
            raise RuntimeError("Private audio seat unavailable")
        env["XDG_RUNTIME_DIR"] = str(runtime)
        target = "agent-out" if play else "virtual-mic"
        command = [
            "pw-cat",
            "-p" if play else "-r",
            "--target",
            target,
            "--rate",
            rate,
            "--channels",
            "1",
            "--format",
            "s16",
            "--latency",
            "20ms",
            "-",
        ]
    elif sys.platform == "linux" and shutil.which("pw-cat"):
        command = [
            "pw-cat",
            "-p" if play else "-r",
            "--rate",
            rate,
            "--channels",
            "1",
            "--format",
            "s16",
            "--latency",
            "20ms",
            "-",
        ]
    else:
        command = [
            sys.executable,
            "-u",
            "-m",
            "apps.desktop.scripts.windwalker_audio",
            "play" if play else "record",
        ]
    return command, env


async def audio_pipe(play: bool):
    command, env = audio_command(play)
    return await asyncio.create_subprocess_exec(
        *command,
        env=env,
        stdin=subprocess.PIPE if play else subprocess.DEVNULL,
        stdout=subprocess.DEVNULL if play else subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )


def preflight(speak: bool):
    if sys.platform == "linux" and shutil.which("pw-cat"):
        audio_command(False)
        return
    if os.environ.get("HUD_QA"):
        raise RuntimeError("Private audio requires PipeWire")
    sd = import_module("sounddevice")
    sd.check_input_settings(channels=1, dtype="int16", samplerate=16000)
    if speak:
        sd.check_output_settings(channels=1, dtype="int16", samplerate=24000)


def native_audio(mode):
    if (
        os.environ.get("HUD_QA")
        or mode not in ("play", "record")
        or os.environ.get("HUD_WINDWALKER_DEV") != "1"
    ):
        raise SystemExit(2)
    sd = import_module("sounddevice")
    if mode == "play":
        with sd.RawOutputStream(samplerate=24000, channels=1, dtype="int16") as speaker:
            while pcm := sys.stdin.buffer.read(960):
                speaker.write(pcm)
    else:
        with sd.RawInputStream(samplerate=16000, channels=1, dtype="int16") as mic:
            while True:
                data, _overflow = mic.read(800)
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()


if __name__ == "__main__":
    native_audio(sys.argv[1] if len(sys.argv) == 2 else "")
