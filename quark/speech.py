"""Optional local voice playback and push-to-talk transcription."""

import json
import re
import select
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from .native import NoRedirects, completion_url


def speech_text(text: str) -> str:
    prose = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1[ \t]*$|^ {0,3}(`{3,}|~{3,}).*\Z", "", text)
    lines = [line for line in prose.splitlines() if not line.startswith(("    ", "\t")) and "|" not in line]
    prose = re.sub(r"`[^`]*`", "", "\n".join(lines))
    prose = re.sub(r"(?i)\b(?:bearer\s+\S+|(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{8,})", "[redacted]", prose)
    return prose.strip()[:4000]


def speak(text: str, voice: str | None, rate: int | None = None) -> None:
    prose = speech_text(text)
    if not prose:
        raise ValueError("There is no prose to read aloud.")
    if rate is not None and not 80 <= rate <= 400:
        raise ValueError("Speech rate must be between 80 and 400 words per minute.")
    if sys.platform != "darwin":
        executable = shutil.which("espeak-ng")
        if executable is None:
            raise ValueError("Install eSpeak NG for local Linux speech playback.")
        args = [executable, "--stdin"]
    else:
        args = ["/usr/bin/say", "-f", "-"]
    if voice is not None:
        args.extend(["-v", voice])
    if rate is not None:
        args.extend(["-r" if sys.platform == "darwin" else "-s", str(rate)])
    try:
        subprocess.run(args, input=prose, text=True,
                       stdout=subprocess.DEVNULL, timeout=90, check=True)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise ValueError("Speech playback did not complete.") from exc


@contextmanager
def record_audio(device: str):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or (sys.platform != "darwin" and not sys.platform.startswith("linux")):
        raise ValueError("The microphone adapter requires FFmpeg on macOS or Linux.")
    if not sys.stdin.isatty():
        raise ValueError("Microphone input requires an interactive terminal.")
    if not device or not device.isprintable():
        raise ValueError("Use a valid microphone input name.")
    if sys.platform == "darwin":
        audio_format, source = "avfoundation", f":{device}"
    elif device.startswith("alsa:"):
        audio_format, source = "alsa", device.removeprefix("alsa:")
    else:
        audio_format, source = "pulse", device
    with tempfile.TemporaryDirectory(prefix="quark-voice-") as directory:
        recording = Path(directory) / "recording.wav"
        print("Recording for up to 20 seconds. Press Enter to stop; Ctrl-C cancels.", flush=True)
        try:
            with subprocess.Popen([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-f", audio_format, "-i", source,
                "-t", "20", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(recording),
            ], stdin=subprocess.PIPE, start_new_session=True) as process:
                try:
                    if select.select([sys.stdin], [], [], 20)[0]:
                        sys.stdin.readline()
                        try:
                            process.stdin.write(b"q\n")
                            process.stdin.flush()
                        except BrokenPipeError:
                            pass
                    if process.wait(timeout=5) != 0:
                        raise ValueError("FFmpeg could not record audio from that input.")
                finally:
                    if process.poll() is None:
                        process.kill()
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Microphone recording did not complete.") from exc
        if not 44 < recording.stat().st_size <= 700_000:
            raise ValueError("Recording was empty or exceeded the size limit.")
        yield recording


def record_local_transcript(model_path: Path, device: str) -> str:
    executable = shutil.which("whisper-cli")
    if executable is None:
        raise ValueError("Install the official whisper.cpp CLI before using local transcription.")
    model = model_path.expanduser().resolve(strict=True)
    if not model.is_file():
        raise ValueError("Choose an existing local whisper.cpp model file.")
    with record_audio(device) as recording:
        output = recording.with_name("transcript")
        try:
            subprocess.run([
                executable, "--model", str(model), "--file", str(recording),
                "--output-txt", "--output-file", str(output), "--no-timestamps",
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=90, check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Offline transcription did not complete.") from exc
        with output.with_suffix(".txt").open("rb") as source:
            data = source.read(65_537)
        if len(data) > 65_536:
            raise ValueError("Offline transcript exceeded the size limit.")
        return data.decode("utf-8")


def record_transcript(base_url: str, device: str, model: str, key: str | None, approve) -> str:
    if not model or not model.isprintable():
        raise ValueError("Use a valid transcription model ID.")
    endpoint = completion_url(base_url).removesuffix("/chat/completions") + "/audio/transcriptions"
    with record_audio(device) as recording:
        with recording.open("rb") as source:
            audio = source.read(700_001)
        if not 44 < len(audio) <= 700_000:
            raise ValueError("Recording was empty or exceeded the size limit.")
        target = urlsplit(endpoint)
        if target.hostname not in {"127.0.0.1", "::1"} and not approve("send recording", {"endpoint": endpoint}):
            raise ValueError("Sending the recording was not authorized.")
        boundary = uuid4().hex
        prefix = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"recording.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
        request = Request(
            endpoint, data=prefix + audio + f"\r\n--{boundary}--\r\n".encode(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        if key:
            request.add_header("Authorization", f"Bearer {key}")
        opener = build_opener(ProxyHandler({}), NoRedirects())
        try:
            with opener.open(request, timeout=30) as response:
                raw = response.read(65_537)
        except HTTPError as exc:
            exc.close()
            raise ValueError(f"Transcription service returned HTTP {exc.code}.") from exc
        if len(raw) > 65_536:
            raise ValueError("Transcription response exceeded the size limit.")
        result = json.loads(raw)
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError("Transcription service did not return text.")
        return result["text"]
