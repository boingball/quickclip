"""Find and export highlights from local OBS recordings."""
import argparse
from array import array
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager, nullcontext
import csv
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from difflib import SequenceMatcher
from fractions import Fraction
from functools import lru_cache
import hashlib
from itertools import islice
from random import Random
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock


@dataclass(frozen=True)
class Recording:
    duration: float
    audio: tuple[str, ...]
    frame_size: tuple[int, int] = (1920, 1080)


@dataclass(frozen=True)
class Clip:
    start: float
    end: float
    reasons: tuple[str, ...]
    # (time in the recording, reason) for each detection inside the clip.
    cues: tuple[tuple[float, str], ...] = ()


@dataclass(frozen=True)
class VideoAcceleration:
    encode: bool = False
    decode: bool = False


@dataclass
class BatchResult:
    source: Path
    clips: list[Clip]
    exports: list[Path]
    errors: list[str]
    audio_tracks: int | None = None
    feed_scanned: bool = False
    feed_rows: Counter = field(default_factory=Counter)
    feed_mentions: int = 0
    feed_left_mentions: int = 0
    feed_right_mentions: int = 0
    feed_unknown_mentions: int = 0
    feed_green_mentions: int | None = None
    feed_lookalikes: Counter = field(default_factory=Counter)
    feed_matches: int = 0
    badge_samples: int | None = None
    badge_score_samples: int = 0
    badge_reference_loaded: bool = False
    badge_reference_matches: int = 0
    badge_feed_matches: int | None = None
    feed_uncertain_rows: int = 0


RECORDING_EXTENSIONS = (".mkv", ".mp4", ".mov", ".ts", ".flv", ".webm")
DEFAULT_MONTAGE_WORKERS = min(4, os.cpu_count() or 1)
BACKGROUND = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
RADEON_DECODE_ARGS = ["-xerror", "-init_hw_device", "d3d11va=radeon:,vendor_id=0x1002",
                      "-hwaccel", "d3d11va", "-hwaccel_device", "radeon"]
MONTAGE_CACHE_VERSION = 2
FLAC_ARGS = ["-c:a", "flac", "-frame_size:a", "4096"]

MONTAGE_CHECKPOINTS = ".quickclip-montage-resume"


class MontagePaused(Exception):
    pass


# Running FFmpeg and Tesseract processes, so quitting can stop them all at once.
_children = set()
_children_lock = Lock()


@contextmanager
def tracked(process):
    with _children_lock:
        _children.add(process)
    try:
        yield process
    finally:
        with _children_lock:
            _children.discard(process)


def kill_children():
    """Stop every FFmpeg and Tesseract process QuickClip started."""
    with _children_lock:
        processes = list(_children)
    for process in processes:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass


def run(command, input=None, **kwargs):
    stdin = subprocess.PIPE if input is not None else subprocess.DEVNULL
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          **BACKGROUND, **kwargs) as process, tracked(process):
        stdout, stderr = process.communicate(input)
    if process.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip() or
                           f"{command[0]} exited with status {process.returncode}")
    return stdout


def run_export(command, description, progress, duration=None):
    """Report ffmpeg video output as it is written and retain stderr for failures."""
    command = command[:1] + ["-xerror", "-abort_on", "empty_output_stream", "-nostats", "-stats_period", "1", "-progress", "pipe:1"] + command[1:]
    invocation = json.dumps(command, ensure_ascii=False)
    progress(f"{description} · FFmpeg argv: {invocation}")
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8",
                              errors="replace", **BACKGROUND) as process, tracked(process):
            stats = {}
            seconds = 0.0
            try:
                for line in process.stdout:
                    key, separator, value = line.strip().partition("=")
                    if not separator:
                        continue
                    stats[key] = value.strip()
                    if key != "progress":
                        continue
                    frame = stats.get("frame", "")
                    if frame.isdecimal() and int(frame) > 0:
                        details = [description]
                        timestamp = stats.get("out_time_us", "")
                        if timestamp.lstrip("-").isdecimal():
                            seconds = max(seconds, int(timestamp) / 1_000_000)
                            if duration:
                                details.append(f"{min(99, int(100 * seconds / duration))}%")
                            span = f" / {duration:.1f}s" if duration is not None else ""
                            details.append(f"{seconds:.1f}s{span} written")
                        details.append(f"{frame} frames")
                        speed = stats.get("speed", "")
                        if speed.endswith("x"):
                            details.append(speed)
                        progress(" · ".join(details))
                    stats.clear()
                if process.wait():
                    errors.seek(0)
                    diagnostic = errors.read().decode(errors="replace").strip()
                    progress(f"{description} · FFmpeg exit {process.returncode} · {diagnostic}")
                    raise RuntimeError(f"{description} failed. {diagnostic}\nFFmpeg argv: {invocation}")
            finally:
                if process.poll() is None:
                    process.kill()


@lru_cache(maxsize=8)
def ffmpeg_features(executable, listing):
    return run([executable, "-hide_banner", listing]).decode(errors="replace").split()


@lru_cache(maxsize=2)
def hevc_amf_10bit_available():
    """Whether this FFmpeg build advertises AMF HEVC with P010 input."""
    executable = shutil.which("ffmpeg")
    if executable is None or "hevc_amf" not in ffmpeg_features(executable, "-encoders"):
        return False
    try:
        help_text = run([executable, "-hide_banner", "-h", "encoder=hevc_amf"]).decode(errors="replace")
    except RuntimeError:
        return False
    formats = re.search(r"Supported pixel formats:\s*([^\r\n]+)", help_text)
    return formats is not None and "p010le" in formats.group(1).split()


# H.273 code points for the HEVC VUI, by FFmpeg's colour names.
HEVC_PRIMARIES = {"bt709": 1, "bt470bg": 5, "smpte170m": 6, "bt2020": 9, "smpte432": 12}
HEVC_TRANSFERS = {"bt709": 1, "smpte170m": 6, "bt2020-10": 14, "smpte2084": 16, "arib-std-b67": 18}
HEVC_MATRICES = {"bt709": 1, "bt470bg": 5, "smpte170m": 6, "bt2020nc": 9, "bt2020c": 10}


def hdr_colour_profile(video):
    """The HDR transfer, primaries, matrix and range of a probed stream, or None.

    Game capture often tags only the transfer. HDR10 and HLG are BT.2020 with the
    non-constant-luminance matrix, so missing primaries or matrix are filled in.
    """
    if video.get("color_transfer") not in HDR_TRANSFERS:
        return None
    return {"transfer": video["color_transfer"], "primaries": video.get("color_primaries") or "bt2020",
            "space": video.get("color_space") or "bt2020nc",
            "range": "pc" if video.get("color_range") == "pc" else "tv"}


# Set once a Radeon HDR encode has failed every way it can be tried, so the
# remaining clips go straight to the CPU instead of failing again each time.
_hdr_amf_failure = None


def hevc_amf_hdr_unavailable():
    """Why AMF HEVC cannot be tried for HDR, or None when it can."""
    executable = shutil.which("ffmpeg")
    if executable is None or "hevc_amf" not in ffmpeg_features(executable, "-encoders"):
        return "this FFmpeg build has no hevc_amf encoder"
    return _hdr_amf_failure


def hevc_amf_hdr_args(profile, *, main10_profile=True):
    """AMF HEVC Main10 options for P010 HDR, with the colour tags for the container.

    No bitstream filter here: hevc_metadata cannot parse AMF's parameter sets when the
    encoder starts ("VPS id 0 not available") and stops the encode. A stream that comes
    out without its colour description is stamped afterwards (stamp_hevc_colour).
    """
    args = ["-c:v", "hevc_amf", "-pix_fmt:v", "p010le"]
    if main10_profile:
        args += ["-profile:v", "main10"]
    full = profile.get("range") == "pc"
    args += ["-usage:v", "transcoding", "-quality:v", "quality", "-rc:v", "cqp", "-qp_i:v", "18", "-qp_p:v", "20",
             "-colorspace", profile["space"], "-color_primaries", profile["primaries"],
             "-color_trc", profile["transfer"], "-color_range", "pc" if full else "tv"]
    return args


def stamp_hevc_colour(path, profile, progress=print):
    """Write the HDR colour description into an HEVC file that lacks it, without re-encoding.

    Returns whether the file now reads as the given HDR profile.
    """
    if hdr_stream_matches(path, profile):
        return True
    codes = (HEVC_PRIMARIES.get(profile["primaries"]), HEVC_TRANSFERS.get(profile["transfer"]),
             HEVC_MATRICES.get(profile["space"]))
    executable = shutil.which("ffmpeg")
    if None in codes or not executable or "hevc_metadata" not in ffmpeg_features(executable, "-bsfs"):
        return False
    full = int(profile.get("range") == "pc")
    stamped = path.with_name("stamped-" + path.name)
    stamped.unlink(missing_ok=True)
    try:
        run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
             "-map", "0", "-c", "copy", "-bsf:v",
             f"hevc_metadata=colour_primaries={codes[0]}:transfer_characteristics={codes[1]}:"
             f"matrix_coefficients={codes[2]}:video_full_range_flag={full}",
             "-colorspace", profile["space"], "-color_primaries", profile["primaries"],
             "-color_trc", profile["transfer"], "-color_range", "pc" if full else "tv", str(stamped)])
    except (OSError, RuntimeError) as error:
        stamped.unlink(missing_ok=True)
        progress(f"Could not add the HDR colour tags without re-encoding. {str(error).partition(chr(10))[0]}")
        return False
    if not hdr_stream_matches(stamped, profile):
        stamped.unlink(missing_ok=True)
        return False
    stamped.replace(path)
    return True


def hdr_stream_matches(path, profile, codec="hevc"):
    """Whether the encoded file kept 10-bit depth and the HDR colour tags."""
    try:
        video = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries",
                                "stream=codec_name,pix_fmt,color_transfer,color_primaries,color_space,color_range",
                                "-of", "json", str(path)]))["streams"][0]
    except (IndexError, KeyError, OSError, RuntimeError, ValueError):
        return False
    return (video.get("codec_name") == codec and video.get("pix_fmt") == "yuv420p10le"
            and video.get("color_transfer") == profile["transfer"]
            and video.get("color_primaries") == profile["primaries"]
            and video.get("color_space") == profile["space"]
            and video.get("color_range") == profile.get("range", "tv"))


def encode_hdr_amf(command, streams, encoded, progress, acceleration, duration, profile):
    """Encode 10-bit HDR with the Radeon (AMF HEVC Main10). False means use the CPU instead.

    The encoder is tried rather than judged by `ffmpeg -h encoder=hevc_amf`, whose
    pixel-format list differs between builds; a failure is reported and remembered.
    """
    global _hdr_amf_failure
    if not acceleration.encode:
        return False
    reason = hevc_amf_hdr_unavailable()
    if reason is not None:
        progress(f"Radeon HDR encoding skipped: {reason}.")
        return False
    radeon = command[:1] + RADEON_DECODE_ARGS + command[1:]
    plans = [(radeon, True, "Radeon decoding and HEVC Main10 encoding")] if acceleration.decode else []
    plans += [(command, True, "CPU decoding and Radeon HEVC Main10 encoding"),
              (command, False, "Radeon HEVC encoding of P010 (no profile option)")]
    failures = []
    for options, main10, description in plans:
        progress(f"Trying {description}…")
        encoded.unlink(missing_ok=True)
        try:
            run_export(options + ["-threads:v", "2"] + streams + hevc_amf_hdr_args(profile, main10_profile=main10)
                       + [str(encoded)], description, progress, duration)
        except RuntimeError as error:
            failures.append(f"{description}: {str(error).partition(chr(10))[0]}")
            progress(f"{description} failed. {failures[-1]}")
            continue
        if stamp_hevc_colour(encoded, profile, progress):
            return True
        failures.append(f"{description}: the result lost the 10-bit HDR format or colour tags")
        progress(failures[-1])
    encoded.unlink(missing_ok=True)
    _hdr_amf_failure = "AMF HEVC Main10 failed earlier in this session (" + " | ".join(failures) + ")"
    progress(f"Radeon HDR encoding failed; using the CPU from now on. {' | '.join(failures)}")
    return False


def resolve_video_acceleration(requested, progress=print):
    if not (requested.encode or requested.decode):
        return requested
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("Install ffmpeg and add it to PATH.")
    encoders = ffmpeg_features(executable, "-encoders")
    encode = requested.encode and ("h264_amf" in encoders or "hevc_amf" in encoders)
    decode = requested.decode and "d3d11va" in ffmpeg_features(executable, "-hwaccels")
    if requested.encode and not encode:
        progress("This FFmpeg build lacks usable Radeon AMF encoding. Using CPU encoding.")
    if requested.decode and not decode:
        progress("This FFmpeg build lacks D3D11VA. Using CPU decoding.")
    return VideoAcceleration(encode, decode)


def last_packet_time(path):
    try:
        listing = run(["ffprobe", "-v", "quiet", "-select_streams", "V:0", "-show_entries",
                       "packet=pts_time,duration_time", "-of", "csv=p=0", str(path)])
    except (OSError, RuntimeError):
        return 0
    end = 0
    for line in listing.decode(errors="replace").splitlines():
        parts = line.strip().rstrip(",").split(",")
        try:
            end = max(end, float(parts[0]) + (float(parts[1]) if len(parts) > 1 and parts[1] else 0))
        except ValueError:
            continue
    return end


def probe(path):
    info = json.loads(run(["ffprobe", "-v", "error", "-show_format",
                           "-show_streams", "-of", "json", str(path)]))
    video = next((s for s in info["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("Select a recording with a video stream.")
    audio = tuple(s.get("tags", {}).get("title", s["codec_name"])
                  for s in info["streams"] if s["codec_type"] == "audio")
    try:
        duration = float(info["format"].get("duration", 0))
    except ValueError:
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        # Recordings cut off mid-write (a crash, a full disk, an interrupted replay save)
        # have no duration or seek index. Use the last video packet instead.
        duration = last_packet_time(path)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("The recording needs a readable duration.")
    frame_size = (video["width"], video["height"])
    if any(abs(side.get("rotation", 0)) % 180 == 90 for side in video.get("side_data_list", [])):
        frame_size = frame_size[::-1]
    return Recording(duration, audio, frame_size)


def blocks(command, size):
    """Read fixed-size chunks while keeping FFmpeg's diagnostics off the data pipe."""
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, **BACKGROUND) as process, \
                tracked(process):
            try:
                while data := process.stdout.read(size):
                    yield data
                if process.wait():
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode(errors="replace").strip()
                                       or "FFmpeg decoding failed.")
            finally:
                if process.poll() is None:
                    process.kill()


def video_blocks(command, size, hardware_decode, progress):
    completed = 0
    if hardware_decode:
        progress("Decoding video with Radeon D3D11VA…")
        try:
            with closing(blocks(command[:1] + RADEON_DECODE_ARGS + command[1:], size)) as frames:
                for data in frames:
                    if len(data) != size:
                        raise RuntimeError("Radeon decoder returned a partial frame.")
                    completed += 1
                    yield data
            return
        except RuntimeError:
            progress("Radeon decoding failed. Continuing with CPU decoding.")
    with closing(blocks(command, size)) as frames:
        yield from islice(frames, completed, None)



def decode(path, *input_options):
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-copyts", "-start_at_zero", *input_options, "-i", str(path)]


PREVIEW_HEIGHT = 720
HDR_TRANSFERS = ("arib-std-b67", "smpte2084")
SDR_TONEMAP = ("zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv")
SDR_TAGS = "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709"


def audio_tempo(speed):
    """FFmpeg atempo filters for playback rates below one half."""
    values = []
    while speed < .5:
        values.append("atempo=0.5")
        speed /= .5
    values.append(f"atempo={speed:.6f}")
    return ",".join(values)


def preview_command(path, start, duration, hardware_decode=False, speed=1.0):
    """FFmpeg command that streams a 720p SDR copy of part of a recording for FFplay.

    FFplay alone opens 4K captures at full size and cannot use the Radeon decoder, so a 4K
    AV1 replay can overflow the screen or stall. FFmpeg decodes (on the GPU when asked; it
    falls back to the CPU by itself), shrinks the picture and converts HDR to SDR first.
    """
    try:
        transfer = run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries",
                        "stream=color_transfer", "-of", "csv=p=0", str(path)]).decode().strip()
    except (OSError, RuntimeError):
        transfer = ""
    picture = f"scale=-2:'min({PREVIEW_HEIGHT},ih)':flags=bicubic"
    if transfer in HDR_TRANSFERS and "zscale" in ffmpeg_features("ffmpeg", "-filters"):
        picture += "," + SDR_TONEMAP
    picture += ",format=yuv420p"
    if speed != 1:
        picture += f",setpts=(PTS-STARTPTS)/{speed:.6f}"
    hardware = ["-hwaccel", "d3d11va"] if hardware_decode else []
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *hardware,
            "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(path),
            "-map", "0:V:0", "-map", "0:a:0?", "-vf", picture,
            "-af", audio_tempo(speed) if speed != 1 else "anull",
            "-c:v", "rawvideo", "-c:a", "pcm_s16le", "-ac", "2", "-f", "nut", "pipe:1"]


def audio_levels(path, track):
    # Measure RMS in 100 ms windows, after aligning audio to the recording clock.
    command = decode(path) + ["-map", f"0:a:{track - 1}", "-vn", "-ac", "1",
                              "-af", "aresample=8000:first_pts=0",
                              "-f", "s16le", "pipe:1"]
    for data in blocks(command, 1600):
        samples = array("h", data)
        if sys.byteorder != "little":
            samples.byteswap()
        yield sum(value * value for value in samples) / (len(samples) * 32768 ** 2)


def detect_mic_track(path, recording, progress):
    tracks = list(enumerate(recording.audio, 1))
    named = [index for index, title in tracks
             if re.fullmatch(r"(?:my |local |obs )?(?:mic|microphone)(?: input)?",
                             title.strip(), re.IGNORECASE)]
    if len(named) == 1:
        progress(f"Auto-selected mic track {named[0]} ({recording.audio[named[0] - 1]}) by name.")
        return named[0], None

    candidates = []
    for index, title in tracks:
        progress(f"Checking audio track {index}/{len(tracks)} ({title})")
        levels = list(audio_levels(path, index))
        if not levels:
            continue
        upper = sorted(levels)[int(.995 * (len(levels) - 1))]
        # Allow a low, steady mic noise floor if bursts are much louder.
        quiet_limit = max(10 ** (-48 / 10), min(10 ** (-34 / 10), upper / 100))
        quiet = sum(level <= quiet_limit for level in levels) / len(levels)
        active = sum(level >= quiet_limit * 10 ** (8 / 10) for level in levels)
        progress(f"Track {index}: {quiet:.0%} quiet, {active / len(levels):.0%} active.")
        if quiet >= .35 and active >= max(3, .005 * len(levels)):
            candidates.append((index, levels))
    if len(candidates) == 1:
        index, levels = candidates[0]
        progress(f"Auto-selected mic track {index} ({recording.audio[index - 1]}).")
        return index, levels
    detail = ("Several tracks have quiet gaps and bursts: "
              + ", ".join(str(index) for index, _ in candidates)
              if candidates else "No track had enough quiet gaps and audible bursts")
    raise ValueError(f"{detail}. Play the audio tracks to identify yours, then select it manually.")


def microphone_events(levels, threshold, duration, reason, progress, *, stop=None):
    cutoff = 10 ** (threshold / 10)
    for index, level in enumerate(levels):
        if stop is not None and stop.is_set():
            return
        if index % 300 == 0:
            progress(f"Scanning microphone at {index / 10:.0f} / {duration:.0f}s")
        if level >= cutoff:
            yield index / 10, reason


# Fractions of the full video, in width, height, left, top order.
FEED = (.42, .30, .58, .0)
SCORE = (.44, .38, .28, .34)
KILL_BADGE_REGION = (.48, .20, .16, .60)
KILL_AWARD_REGION = (.34, .15, .19, .53)
KILL_BADGE_PATTERN = re.compile(r"\bKILL\b(?!\s+ASSIST\b)|\bHEAD\s?SHOT\b", re.IGNORECASE)
# Score badges that are not kills. Some carry a skull or a similar icon beside their score,
# so without a readable KILL badge they would pass for one.
NON_KILL_BADGE = re.compile(
    r"\b(?:ASSIST|CAPTURED?|ORDER\s+COMPLETED|REVIVED?|RESUPPLY|REPAIR(?:ED)?|HEAL(?:ED)?|SPOT(?:TED)?"
    r"|M\s*-?\s*COM|ARMED|DISARMED|GAUNTLET|MAN\s+DOWN|TERRITORY"
    r"|(?<!VEHICLE )(?<!HELICOPTER )DESTROYED)\b", re.IGNORECASE)
# "KILL x3", "DOUBLE KILL" and the like: how many kills the badge counts at once.
BADGE_KILL_COUNT = re.compile(r"\bKILL\s*[x×]\s*([2-9])\b|\b(DOUBLE|TRIPLE|QUAD)\s+KILL\b", re.IGNORECASE)
BADGE_KILL_WORDS = {"double": 2, "triple": 3, "quad": 4}
# Awards read from badges, usable in --only-weapon without a saved icon.
BADGE_AWARDS = frozenset({"headshot", "ballistic", "flying ace"})
# Seconds after a KILL badge to keep reading badges that arrive one after another.
BADGE_FOLLOW_UP = (.5, 1, 1.5)
DEFAULT_SCORE = r"\+\s*[0-9]{2,5}\b|\b[0-9]{2,5}\s*XP\b"
NAME_TOKEN = re.compile(r"(?=[\w.-]*[^\W\d_])[\w.-]{3,32}")
OCR_LOOKALIKES = ("o0", "il1", "s5", "b8", "z2")
GREEN_PLAYER = "Green player"
FAINT_TEXT = "Faint text"
LOCAL_CONTRAST = "Local contrast"
OCR_MODES = ("Grayscale", "Bright text", "Colored HUD", GREEN_PLAYER, FAINT_TEXT, LOCAL_CONTRAST)
KILL_BADGE_MODE = OCR_MODES[0]
KILL_BADGE_PAGE_MODE = "11"
KILL_BADGE_TEXT_LUT = bytes(0 if value >= 175 else 255 for value in range(256))
OCR_PATCH_SIZE = 12
OCR_MODE_ARGS = dict(zip(("grayscale", "bright", "colored", "green", "faint", "local"), OCR_MODES))
# Half-second samples a player's kill-feed line count is remembered, to ride out OCR dropouts.
FEED_KILL_MEMORY = 6
# A kill line stays in the feed for about 10 s. Remember readable victims a little longer so
# a line read again later is not taken for a new kill.
FEED_VICTIM_MEMORY = 24
FEED_VICTIM_CONFIDENCE = 30
# How long a kill reported without a readable victim can still be matched to one.
FEED_UNNAMED_MEMORY = 12
OCR_WIDTH, OCR_HEIGHT = 960, 480
OCR_HEADER = f"P5\n{OCR_WIDTH} {OCR_HEIGHT}\n255\n".encode("ascii")
OCR_CONFIDENCE = 60


@dataclass(frozen=True)
class OCRWord:
    text: str
    confidence: float
    left: int
    top: int
    width: int
    height: int
    green: bool

    @property
    def right(self):
        return self.left + self.width

    @property
    def centre(self):
        return self.left + self.width / 2

    @property
    def middle(self):
        return self.top + self.height / 2


@dataclass(frozen=True)
class OCRRow:
    words: tuple[OCRWord, ...]
    divider: float | None = None
    edge: float | None = None

    @property
    def text(self):
        return " ".join(word.text for word in self.words)

    @property
    def readable(self):
        return any(word.confidence >= OCR_CONFIDENCE and NAME_TOKEN.fullmatch(word.text)
                   for word in self.words)

    def side(self, word):
        if self.divider is not None:
            return "left" if word.centre < self.divider else "right"
        if self.edge is not None:
            # Kill-feed lines end at the same right edge. A killer's name is followed by
            # the weapon icon and the victim, so it ends well short of that edge even when
            # the victim's name is too faint to read.
            return "left" if word.right < self.edge - 2.5 * word.height else "right"
        return "unknown"

    def name_sides(self, pattern):
        for spelling, side, green, _ in self.name_words(pattern):
            yield spelling, side, green

    def name_words(self, pattern):
        """Yield each match's spelling, side, whether it is green, and its last OCR word."""
        spans = []
        start = 0
        for word in self.words:
            end = start + len(word.text)
            spans.append((start, end, word))
            start = end + 1
        for match in pattern.finditer(self.text):
            hits = [word for start, end, word in spans if start < match.end() and end > match.start()]
            if hits:
                sides = {self.side(word) for word in hits}
                side = sides.pop() if len(sides) == 1 else "unknown"
                yield match.group(), side, all(word.green for word in hits), hits[-1]


@dataclass(frozen=True)
class SkullReference:
    box: tuple[float, float, float, float]
    pixels: tuple[int, ...]

    def __post_init__(self):
        if (len(self.box) != 4 or not all(isinstance(value, (int, float)) and math.isfinite(value)
                                          for value in self.box)
                or not (-3.1 <= self.box[0] <= 0 and -.6 <= self.box[1] <= 1.6)
                or not all(.3 <= size <= 2.5 for size in self.box[2:])
                or len(self.pixels) != OCR_PATCH_SIZE ** 2
                or not all(type(value) is int and 0 <= value <= 255 for value in self.pixels)):
            raise ValueError("Invalid skull reference.")


@dataclass(frozen=True)
class WeaponReference:
    label: str
    mode: str
    box: tuple[float, float, float, float]
    pixels: tuple[int, ...]

    def __post_init__(self):
        if (not isinstance(self.label, str) or not self.label.strip() or len(self.label) > 32
                or self.mode not in OCR_MODES or len(self.box) != 4
                or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in self.box)
                or not all(.2 <= size <= 12 for size in self.box[2:])
                or len(self.pixels) != OCR_PATCH_SIZE ** 2
                or not all(type(value) is int and 0 <= value <= 255 for value in self.pixels)):
            raise ValueError("Invalid weapon reference.")


@dataclass(frozen=True)
class KillFeedOptions:
    region: tuple[float, float, float, float] = FEED
    any_mention: bool = False
    fallback_track: int | str = 0
    threshold: float = -18
    mode: str = OCR_MODES[0]
    divider: float | None = None
    badge: bool = False
    skull_reference: SkullReference | None = None
    weapon_references: tuple[WeaponReference, ...] = ()
    badge_feed_details: bool = False


def parse_feed_region(text):
    try:
        left, top, width, height = (float(part) / 100 for part in text.split(","))
    except ValueError as error:
        raise ValueError("Enter crop percentages as left, top, width, height.") from error
    if not (0 <= left <= .99 and 0 <= top <= .99 and .01 <= width <= 1 and .01 <= height <= 1
            and left + width <= 1.0000001 and top + height <= 1.0000001):
        raise ValueError("Keep the crop within the frame and at least 1% wide and tall.")
    return width, height, left, top


def parse_feed_divider(text):
    try:
        divider = float(text) / 100
        if 0 < divider < 1:
            return divider
    except ValueError:
        pass
    raise ValueError("Enter a kill/death divider between 0 and 100%.")


def feed_divider_x(frame_size, region, divider):
    width, height = frame_size
    crop_width = max(1, int(width * region[0]))
    crop_height = max(1, int(height * region[1]))
    scaled_width = min(OCR_WIDTH, OCR_HEIGHT * crop_width / crop_height)
    return (OCR_WIDTH - scaled_width) / 2 + divider * scaled_width


def find_row_gap(words):
    names = [word for word in words if NAME_TOKEN.fullmatch(word.text) and word.confidence >= 20]
    gaps = [(right.left - left.right, (left.right + right.left) / 2)
            for left, right in zip(names, names[1:])
            if right.left - left.right >= max(5, .4 * min(left.height, right.height))]
    return max(gaps)[1] if gaps else None


def position_feed_rows(rows, fixed_divider):
    if fixed_divider is not None:
        return tuple(OCRRow(row.words, fixed_divider) for row in rows)

    # Tesseract may put the killer and victim in different text blocks.
    groups = []
    for word in sorted((word for row in rows for word in row.words), key=lambda word: -word.height):
        same_row = [row for row in groups
                    if abs(row[0].middle - word.middle) <= .5 * row[0].height
                    and min(row[0].top + row[0].height, word.top + word.height)
                    - max(row[0].top, word.top) >= .5 * word.height]
        if same_row:
            min(same_row, key=lambda row: abs(row[0].middle - word.middle)).append(word)
        else:
            groups.append([word])

    edge = max((word.right for group in groups for word in group), default=None)
    positioned = []
    for group in sorted(groups, key=lambda group: group[0].middle):
        words = tuple(sorted(group, key=lambda word: word.left))
        positioned.append(OCRRow(words, find_row_gap(words), edge))
    return tuple(positioned)


def player_name_pattern(player, allow_lookalikes=False):
    exact = re.escape(player)
    alternatives = [exact]
    if allow_lookalikes and len(player) >= 6 and player.isascii() and player.isalnum():
        for index, char in enumerate(player.lower()):
            for group in OCR_LOOKALIKES:
                if char in group:
                    alternatives.append(exact[:index] + f"[{group}]" + exact[index + 1:])
                    break
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)


def ocr_filter(region, mode):
    width, height, left, top = region
    # Convert to 8 bits before cropping. With 10-bit video (such as HDR game captures),
    # FFmpeg 8 garbles letter edges when an exact crop at an odd offset is converted
    # later, which defeats OCR.
    convert = "format=gray" if mode in (OCR_MODES[0], OCR_MODES[1], LOCAL_CONTRAST) else "format=yuv444p"
    filters = (f"{convert},crop=iw*{width}:ih*{height}:iw*{left}:ih*{top}:exact=1,"
               f"scale={OCR_WIDTH}:{OCR_HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos")
    pad = f"pad={OCR_WIDTH}:{OCR_HEIGHT}:(ow-iw)/2:(oh-ih)/2"
    if mode == FAINT_TEXT:
        # Compare luminance and chroma with the local background before padding.
        # Absolute differences preserve pale and dark strokes in the same row.
        return (filters + ",format=yuv444p,split=2[detail][base];[base]gblur=sigma=9[background];"
                "[detail][background]blend=all_mode=difference,"
                "geq=lum='clip(255-22*max(max(max(lum(X,Y),cb(X,Y)),cr(X,Y))-1,0),0,255)':"
                "cb=128:cr=128:interpolation=nearest,format=gray," + pad + ":color=white,setsar=1")
    if mode == LOCAL_CONTRAST:
        # Stretch each pixel between the darkest and brightest values within ~10 px.
        # Translucent HUD text over bright sky differs from it by only ~15 levels, and
        # mostly in its outline, so a global threshold loses it.
        erode, dilate = ",".join(["erosion"] * 10), ",".join(["dilation"] * 10)
        return (filters + f",format=gray,split=3[y][low][high];[low]{erode},gblur=sigma=3,split=2[min1][min2];"
                f"[high]{dilate},gblur=sigma=3[max];[y][min1]blend=all_expr='A-B'[detail];"
                "[max][min2]blend=all_expr='A-B'[range];"
                "[detail][range]blend=all_expr='clip(255*A/max(B,24),0,255)',"
                + pad + ":color=white,setsar=1")
    filters += "," + pad
    if mode in (OCR_MODES[2], GREEN_PLAYER):
        # Isolate saturated HUD lettering from relatively neutral scenery.
        ink = "if(gte(max(abs(cb(X,Y)-128),abs(cr(X,Y)-128)),22),0,255)"
        if mode == GREEN_PLAYER:
            # Use chroma differences to keep green black and other HUD colors gray.
            cb, cr = "(cb(X,Y)-128)", "(cr(X,Y)-128)"
            green = f"gte(min(-.2*{cb}-2*{cr},-2*{cb}-.5*{cr}),18)"
            ink = f"if({green},0,if(eq({ink},0),92,255))"
        filters += f",format=yuv444p,geq=lum='{ink}':cb=128:cr=128:interpolation=nearest"
    filters += ",format=gray,setsar=1"
    if mode == OCR_MODES[1]:
        filters += ",lut=y='if(gte(val,175),0,255)'"
    return filters


def has_green_ink(frame, row):
    left, top, width, height = (int(row[field]) for field in ("left", "top", "width", "height"))
    green = ink = 0
    for y in range(top, min(top + height, OCR_HEIGHT)):
        start = len(OCR_HEADER) + y * OCR_WIDTH + left
        pixels = frame[start:start + min(width, OCR_WIDTH - left)]
        green += pixels.count(0)
        ink += len(pixels) - pixels.count(255)
    return green >= 3 and green >= .25 * ink


def read_ocr_frame(frame, page_mode, environment, mode):
    text = run(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", page_mode, "tsv"],
               input=frame, env=environment).decode(errors="replace")
    lines = {}
    for row in csv.DictReader(text.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE):
        word = row.get("text")
        if row.get("level") == "5" and word and word.strip():
            key = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
            left, top, width, height = (int(row[field]) for field in ("left", "top", "width", "height"))
            green = mode == GREEN_PLAYER and has_green_ink(frame, row)
            lines.setdefault(key, []).append(OCRWord(word.strip(), float(row["conf"]),
                                                     left, top, width, height, green))
    return tuple(OCRRow(tuple(words)) for words in lines.values())


def preview_ocr_frame(path, seconds, region, mode, page_mode, *, for_ocr=None):
    pixels = run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{seconds:.3f}",
                  "-filter_threads", "1", "-threads:v", "1", "-i", str(path), "-map", "0:V:0",
                  "-an", "-frames:v", "1", "-vf", ocr_filter(region, mode), "-threads:v", "1",
                  "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"])
    if len(pixels) != OCR_WIDTH * OCR_HEIGHT:
        raise ValueError("No preview frame at that time. Try an earlier frame.")
    image = OCR_HEADER + pixels
    ocr_image = for_ocr(image) if for_ocr else image
    rows = read_ocr_frame(ocr_image, page_mode, {**os.environ, "OMP_THREAD_LIMIT": "1"}, mode)
    return image, rows


def preview_feed(path, seconds, region, mode, divider=None):
    image, rows = preview_ocr_frame(path, seconds, region, mode, "6")
    split = feed_divider_x(probe(path).frame_size, region, divider) if divider is not None else None
    return image, position_feed_rows(rows, split), split


def preview_kill_badge(path, seconds):
    image, rows = preview_ocr_frame(path, seconds, KILL_BADGE_REGION, KILL_BADGE_MODE,
                                    KILL_BADGE_PAGE_MODE, for_ocr=badge_text_frame)
    return image, rows, None


def badge_text_frame(frame):
    return OCR_HEADER + frame[len(OCR_HEADER):].translate(KILL_BADGE_TEXT_LUT)


def connected_pixels(points):
    pixels = set(points)
    while pixels:
        stack = [pixels.pop()]
        component = set(stack)
        while stack:
            x, y = stack.pop()
            for point in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if point in pixels:
                    pixels.remove(point)
                    component.add(point)
                    stack.append(point)
        yield component


def skull_shape(component, score_height):
    left = min(x for x, _ in component)
    right = max(x for x, _ in component) + 1
    top = min(y for _, y in component)
    bottom = max(y for _, y in component) + 1
    width, height = right - left, bottom - top
    if not (.55 * score_height <= height <= 1.6 * score_height
            and .55 * height <= width <= 1.35 * height):
        return False
    jaw = {x for x, y in component if y >= bottom - max(1, height // 5)}
    if max(jaw) - min(jaw) + 1 > .85 * width:
        return False

    # Two interior openings on opposite sides distinguish a skull from a generic score icon.
    background = ((x, y) for y in range(top, bottom) for x in range(left, right)
                  if (x, y) not in component)
    eyes = []
    for hole in connected_pixels(background):
        if len(hole) < max(2, width * height * .012):
            continue
        if any(x in (left, right - 1) or y in (top, bottom - 1) for x, y in hole):
            continue
        x = sum(x for x, _ in hole) / len(hole)
        y = sum(y for _, y in hole) / len(hole)
        if top + .2 * height <= y <= top + .73 * height:
            eyes.append((x, y))
    middle = left + width / 2
    return any(x1 < middle < x2 and x2 - x1 >= .2 * width and abs(y1 - y2) <= .2 * height
               for x1, y1 in eyes for x2, y2 in eyes)


def skull_search_area(score):
    height = score.height
    left = max(0, score.left - round(3 * height))
    right = max(left, score.left - max(1, round(.15 * height)))
    top = max(0, score.top - height // 2)
    bottom = min(OCR_HEIGHT, score.top + round(1.55 * height))
    return left, top, right, bottom


def skull_search_preview(frame, score):
    left, top, right, bottom = skull_search_area(score)
    if right <= left or bottom <= top:
        return None
    header = f"P5\n{right - left} {bottom - top}\n255\n".encode("ascii")
    rows = []
    for y in range(top, bottom):
        offset = len(OCR_HEADER) + y * OCR_WIDTH
        rows.append(frame[offset + left:offset + right])
    return header + b"".join(rows)


def sample_ocr_patch(frame, left, top, width, height):
    if left < 0 or top < 0 or left + width > OCR_WIDTH or top + height > OCR_HEIGHT:
        return ()
    columns = [left + width * (2 * x + 1) // (2 * OCR_PATCH_SIZE)
               for x in range(OCR_PATCH_SIZE)]
    offsets = [len(OCR_HEADER) + OCR_WIDTH * (top + height * (2 * y + 1) // (2 * OCR_PATCH_SIZE))
               for y in range(OCR_PATCH_SIZE)]
    return tuple(frame[offset + x] for offset in offsets for x in columns)


def normalize_ocr_patch(pixels):
    if not pixels:
        return ()
    mean = sum(pixels) / len(pixels)
    centered = [pixel - mean for pixel in pixels]
    length = math.sqrt(sum(pixel ** 2 for pixel in centered))
    if length < 5 * math.sqrt(len(pixels)):
        return ()
    return tuple(pixel / length for pixel in centered)


def weapon_anchor(row):
    if row.divider is None:
        return None
    names = [word for word in row.words if NAME_TOKEN.fullmatch(word.text)]
    left = [word for word in names if word.centre < row.divider]
    right = [word for word in names if word.centre >= row.divider]
    if not left or not right:
        return None
    a, b = left[-1], right[0]
    return a.right, b.left, (a.middle + b.middle) / 2, max(a.height, b.height)


def make_weapon_reference(frame, rows, bounds, label, mode):
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    for row in rows:
        anchor = weapon_anchor(row)
        if anchor is None:
            # Without a readable victim, anchor on the nearest name to the left of the icon.
            killers = [word for word in row.words if NAME_TOKEN.fullmatch(word.text) and word.right <= left + 2
                       and left - word.right <= 2 * word.height]
            if not killers:
                continue
            killer = max(killers, key=lambda word: word.right)
            anchor = (killer.right, killer.right + WEAPON_SEARCH_HEIGHTS * killer.height,
                      killer.middle, killer.height)
        start, end, middle, row_height = anchor
        if not (start - 2 <= left < right <= end + 2
                and abs((top + bottom) / 2 - middle) <= .75 * row_height):
            continue
        pixels = sample_ocr_patch(frame, left, top, width, height)
        if normalize_ocr_patch(pixels):
            box = ((left - (start + end) / 2) / row_height, (top - middle) / row_height,
                   width / row_height, height / row_height)
            return WeaponReference(label.strip(), mode, box, pixels)
    raise ValueError("Select a clear weapon icon just after a readable name on one kill-feed row.")


def killer_anchor(row, killer):
    """Search span for the weapon icon after the killer's name, even when the victim is unreadable."""
    following = [word for word in row.words if word.left >= killer.right + killer.height
                 and NAME_TOKEN.fullmatch(word.text) and word.confidence >= 40]
    stop = following[0].left if following else killer.right + WEAPON_SEARCH_HEIGHTS * killer.height
    return killer.right, stop, killer.middle, killer.height


def recognize_weapon(frame, row, references, mode, killer=None):
    """Return the label of the saved weapon icon found on the row, if exactly one matches well.

    Each icon is searched for across the gap after the killer's name, so it is found
    wherever the feed places it and without needing the victim's name.
    """
    anchor = killer_anchor(row, killer) if killer is not None else weapon_anchor(row)
    if anchor is None:
        names = [word for word in row.words if NAME_TOKEN.fullmatch(word.text)]
        if not names:
            return None
        anchor = killer_anchor(row, names[0])
    start, end, middle, height = anchor
    scores = []
    for reference in references:
        if reference.mode != mode:
            continue
        template = normalize_ocr_patch(reference.pixels)
        _, y, width, box_height = (round(value * height) for value in reference.box)
        if not template or width < 2 or box_height < 2:
            continue
        y += round(middle)
        step = max(1, height // 6)
        best = 0
        for x in range(round(start) - 2, round(end) + 3 - width, step):
            for dy in (0, -step, step):
                patch = normalize_ocr_patch(sample_ocr_patch(frame, x, y + dy, width, box_height))
                best = max(best, sum(a * b for a, b in zip(template, patch)))
        scores.append((best, reference.label))
    scores.sort(reverse=True)
    if (scores and scores[0][0] >= WEAPON_MATCH
            and (len(scores) == 1 or scores[0][0] - scores[1][0] >= .04 or scores[0][1] == scores[1][1])):
        return scores[0][1]
    return None


def badge_victim_region(frame_size, score):
    width, height = frame_size
    badge_width, badge_height, badge_left, badge_top = KILL_BADGE_REGION
    crop_width = max(1, int(width * badge_width))
    crop_height = max(1, int(height * badge_height))
    scale = min(OCR_WIDTH / crop_width, OCR_HEIGHT / crop_height)
    pad_x = (OCR_WIDTH - crop_width * scale) / 2
    pad_y = (OCR_HEIGHT - crop_height * scale) / 2
    left = max(badge_left, badge_left + (score.left - 9 * score.height - pad_x) / (width * scale))
    right = min(badge_left + badge_width, badge_left + (score.right + score.height - pad_x) / (width * scale))
    top = max(badge_top, badge_top + (score.top + score.height - pad_y) / (height * scale))
    bottom = min(badge_top + badge_height,
                 badge_top + (score.top + 3.2 * score.height - pad_y) / (height * scale))
    if right - left >= .01 and bottom - top >= .01:
        return right - left, bottom - top, left, top
    return None


def feed_row_names(row):
    if weapon_anchor(row) is None:
        return (), ()
    names = [word for word in row.words if NAME_TOKEN.fullmatch(word.text)]
    return (tuple(word.text for word in names if row.side(word) == "left"),
            tuple(word.text for word in names if row.side(word) == "right"))


def badge_feed_details(path, recording, timestamp, badge_rows, player, feed, stop):
    if stop is not None and stop.is_set():
        return ()
    scores = badge_scores(badge_rows)
    victims = set()
    if scores:
        score = max(scores, key=lambda word: word.confidence)
        region = badge_victim_region(recording.frame_size, score)
        if region:
            _, rows = preview_ocr_frame(path, timestamp, region, OCR_MODES[2], "11")
            hud_words = {"assist", "destroyed", "equipment", "vehicle", "helicopter",
                         "offensive", "defensive", "squad", "killstreak"}
            victims = {word.text.casefold() for row in rows for word in row.words
                       if word.confidence >= 55 and len(word.text) >= 5
                       and NAME_TOKEN.fullmatch(word.text) and word.text.casefold() not in hud_words}
    if not (player or victims):
        return ()

    green_only = feed.mode == GREEN_PLAYER
    player_pattern = player_name_pattern(player, allow_lookalikes=True) if player else None
    divider = (feed_divider_x(recording.frame_size, feed.region, feed.divider)
               if feed.divider is not None else None)

    def read_feed(seconds):
        frame, rows = preview_ocr_frame(path, seconds, feed.region, feed.mode, "6")
        return frame, position_feed_rows(rows, divider)

    baseline = None
    matches = {}
    for seconds in (timestamp, timestamp + .35, timestamp - .35):
        if stop is not None and stop.is_set():
            return ()
        if not 0 <= seconds < recording.duration:
            continue
        frame, rows = read_feed(seconds)
        for row in rows:
            left, right = feed_row_names(row)
            if not (left and right):
                continue
            identity = tuple(" ".join(part).casefold() for part in (left, right))
            is_player = player_pattern is not None and any(
                side == "left" and (green or not green_only)
                for _, side, green in row.name_sides(player_pattern)
            )
            is_victim = any(name.casefold() in victims for name in right)
            if not is_victim:
                if not is_player or timestamp < 1:
                    continue
                if baseline is None:
                    _, earlier = read_feed(timestamp - 1)
                    baseline = {tuple(" ".join(part).casefold() for part in feed_row_names(row))
                                for row in earlier}
                if identity in baseline:
                    continue
            confidence = 2 * is_victim + is_player
            weapon = recognize_weapon(frame, row, feed.weapon_references, feed.mode)
            if identity not in matches:
                matches[identity] = [confidence, " ".join(right), set()]
            match = matches[identity]
            match[0] = max(match[0], confidence)
            if weapon:
                match[2].add(weapon)

    if not matches:
        return ()
    highest = max(match[0] for match in matches.values())
    winners = [match for match in matches.values() if match[0] == highest]
    if len(winners) != 1:
        return ()
    _, victim, weapons = winners[0]
    if len(weapons) == 1:
        return f"Victim: {victim}", f"Weapon: {next(iter(weapons))}"
    return (f"Victim: {victim}",)


def make_skull_reference(frame, score, bounds):
    left, top, right, bottom = bounds
    search_left, search_top, search_right, search_bottom = skull_search_area(score)
    width, height = right - left, bottom - top
    if not (search_left <= left < right <= search_right and search_top <= top < bottom <= search_bottom
            and width >= .3 * score.height and height >= .3 * score.height):
        raise ValueError("Draw a tight box around the whole skull inside the zoomed area.")
    pixels = sample_ocr_patch(frame, left, top, width, height)
    if not normalize_ocr_patch(pixels):
        raise ValueError("That selection has too little contrast. Include the outline and eye sockets.")
    box = tuple(value / score.height for value in (left - score.left, top - score.top, width, height))
    return SkullReference(box, pixels)


def matches_skull_reference(frame, score, reference):
    template = normalize_ocr_patch(reference.pixels)
    if not template:
        return False
    x, y, width, height = (round(value * score.height) for value in reference.box)
    step = max(1, score.height // 12)
    shifts = (0, -step, step, -2 * step, 2 * step)
    for scale in (1, .9, 1.1):
        w, h = max(1, round(width * scale)), max(1, round(height * scale))
        left = score.left + x + (width - w) // 2
        top = score.top + y + (height - h) // 2
        for dx in shifts:
            for dy in shifts:
                pixels = normalize_ocr_patch(sample_ocr_patch(frame, left + dx, top + dy, w, h))
                if sum(expected * actual for expected, actual in zip(template, pixels)) >= .87:
                    return True
    return False


def skull_next_to_score(frame, score):
    left, top, right, bottom = skull_search_area(score)
    samples = [
        (x, y, frame[len(OCR_HEADER) + y * OCR_WIDTH + x])
        for y in range(top, bottom) for x in range(left, right)
    ]
    previous = None
    # Lower the cutoff only in the small area to the left of the score.
    for cutoff in (175, 165, 155, 145, 135, 125, 115):
        ink = {(x, y) for x, y, value in samples if value >= cutoff}
        if ink != previous and any(skull_shape(part, score.height) for part in connected_pixels(ink)):
            return True
        previous = ink
    return False


def badge_scores(rows):
    return [word for row in rows for word in row.words
            if word.confidence >= 70 and 8 <= word.height <= OCR_HEIGHT // 6
            and re.fullmatch(r"[0-9]{2,4}", word.text)]


def kill_awards(rows):
    awards = set()
    for row in rows:
        text = row.text.upper()
        awards.update(re.findall(r"\b(?:BALLISTIC|FLYING ACE)\b", text))
        if re.search(r"\bHEAD\s?SHOT\b", text):
            awards.add("HEADSHOT")
        for index, word in enumerate(row.words[:-1]):
            pair = row.words[index:index + 2]
            if " ".join(part.text.upper() for part in pair) != "NEW BEST":
                continue
            best = pair[-1]
            titles = []
            for candidate in rows:
                first = candidate.words[0]
                if (0 <= first.top - best.top <= 3 * best.height
                        and abs(first.left - word.left) <= 2 * best.height
                        and candidate is not row):
                    titles.append(candidate.words)
            if row.words[index + 2:]:
                titles.append(row.words[index + 2:])
            for title in titles:
                name = " ".join(part.text for part in title).upper()
                if (all(part.confidence >= 55 for part in title)
                        and re.fullmatch(r"[A-Z][A-Z' -]{2,39}", name)
                        and not re.search(r"\b(?:KILL|DESTROYED|NEW BEST)\b", name)):
                    awards.add(name)
    return awards


def badge_kill_count(rows):
    count = 1
    for row in rows:
        for match in BADGE_KILL_COUNT.finditer(row.text):
            count = max(count, int(match.group(1)) if match.group(1) else BADGE_KILL_WORDS[match.group(2).casefold()])
    return count


def badge_target(rows):
    positioned = position_feed_rows(rows, None)
    if any(re.search(r"\bHELICOPTER\s+(?:DESTROYED|KILL)\b", row.text, re.IGNORECASE) for row in positioned):
        return "Target: Helicopter"
    if any(re.search(r"\bVEHICLE\s+DESTROYED\b", row.text, re.IGNORECASE) for row in positioned):
        return "Target: Vehicle"
    return None


def kill_badge_match(frame, rows, reference=None):
    if any(KILL_BADGE_PATTERN.search(row.text) for row in rows):
        return "boxed KILL text"
    if any(NON_KILL_BADGE.search(row.text) for row in rows):
        return None
    for word in badge_scores(rows):
        if reference is not None and matches_skull_reference(frame, word, reference):
            return f"saved skull beside score {word.text}"
        if skull_next_to_score(frame, word):
            return f"skull beside score {word.text}"
    return None


KILL_ID_SEPARATOR = "\x00"
# How far after the killer's name to look for a weapon icon, in text heights.
WEAPON_SEARCH_HEIGHTS = 8
# Normalised correlation a saved weapon icon needs. BF6 rocket icons score 0.85-0.95 on
# their clearest frame, while rifles, SMGs and grenades stay below 0.5.
WEAPON_MATCH = .8
# Half-second samples after a kill to keep looking for its weapon icon.
WEAPON_SEARCH_SAMPLES = 10
KILL_COUNT_PREFIX = "Kills: "


def feed_victim(row, killer):
    """The victim's name on a kill line, when OCR read it confidently."""
    names = [word for word in row.words
             if word.left >= killer.right + killer.height and NAME_TOKEN.fullmatch(word.text)
             and word.confidence >= FEED_VICTIM_CONFIDENCE and len(word.text) >= 4]
    return names[-1].text.casefold() if names else None


def same_name(a, b):
    return SequenceMatcher(None, a, b).ratio() >= .7


class KillTracker:
    """Turn per-sample kill-feed matches into one event per kill.

    Each kill adds one line with the player's name to the feed, and the line stays up for
    several seconds while OCR reads it a little differently from frame to frame. Count the
    player's lines and report a rise above the most seen in the last few seconds, so a line
    that flickers out of OCR for a moment is not reported again.

    A faint feed may be read only one line at a time, so the count alone can miss kills in
    quick succession. A line whose victim is read clearly for the first time is also a new
    kill, unless a kill reported shortly before had no readable victim: then it is that one.
    """

    def __init__(self, memory=FEED_KILL_MEMORY, victim_memory=FEED_VICTIM_MEMORY):
        self.counts = deque(maxlen=memory)
        self.victim_memory = victim_memory
        self.victims = {}
        # Samples of reported kills whose victim was not read yet.
        self.unnamed = deque()
        self.sample = -1

    def update(self, lines):
        """Take (row text, vertical position[, victim]) tuples; return IDs of the rows that are new kills."""
        self.sample += 1
        recent = max(self.counts, default=0)
        self.counts.append(len(lines))
        self.victims = {name: seen for name, seen in self.victims.items()
                        if self.sample - seen <= self.victim_memory}
        while self.unnamed and self.sample - self.unnamed[0] > FEED_UNNAMED_MEMORY:
            self.unnamed.popleft()
        fresh = []
        unnamed = []
        for line in lines:
            victim = line[2] if len(line) > 2 else None
            if victim is None:
                unnamed.append(line)
                continue
            known = [name for name in self.victims if same_name(name, victim)]
            if not known and not any(same_name(victim, other[2]) for other in fresh):
                if self.unnamed:
                    # The victim of a kill already reported, read clearly at last.
                    self.unnamed.popleft()
                else:
                    fresh.append(line)
            for name in known:
                self.victims[name] = self.sample
            self.victims[victim] = self.sample
        # Lines whose victim is already known cannot be new kills.
        counted = min(len(lines) - recent, len(fresh) + len(unnamed))
        added = max(counted, len(fresh))
        if added <= 0:
            return set()
        # Name new victims first, then the lowest unnamed lines: the feed adds new lines at the bottom.
        newest = (fresh + sorted(unnamed, key=lambda line: line[1])[::-1])[:added]
        self.unnamed.extend(self.sample for line in newest if all(line is not other for other in fresh))
        return {f"{line[0]}{KILL_ID_SEPARATOR}{self.sample}.{index}" for index, line in enumerate(newest)}


def ocr_events(path, region, reason, identify, duration, progress, *,
               page_mode="11", stop=None, mode=OCR_MODES[0], for_ocr=None, rounding="near",
               hardware_decode=False, describe=None):
    filters = f"fps=2:start_time=0:round={rounding}," + ocr_filter(region, mode)
    command = decode(path, "-filter_threads", "1", "-threads:v", "1")
    command += ["-map", "0:V:0", "-an", "-vf", filters, "-threads:v", "1",
                "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    tesseract_env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    recent = deque(maxlen=3)
    last_frame = None
    with closing(video_blocks(command, OCR_WIDTH * OCR_HEIGHT, hardware_decode, progress)) as frames:
        for index, data in enumerate(frames):
            if stop is not None and stop.is_set():
                return
            if len(data) != OCR_WIDTH * OCR_HEIGHT:
                raise RuntimeError("FFmpeg returned a partial video frame.")
            timestamp = index / 2
            if index % 20 == 0:
                progress(f"Scanning {reason.lower()} at {timestamp:.0f} / {duration:.0f}s")
            if data != last_frame:
                frame = OCR_HEADER + data
                ocr_frame = for_ocr(frame) if for_ocr else frame
                rows = read_ocr_frame(ocr_frame, page_mode, tesseract_env, mode)
                last_frame = data
            matches = identify(rows, frame)
            previous = set().union(*recent)
            if matches - previous:
                yield timestamp, reason
                if describe:
                    for detail in describe(rows, frame, matches - previous, timestamp):
                        yield timestamp, detail
            recent.append(matches)


def find_clips(events, duration, before, after):
    clips = []
    for timestamp, reason in sorted(events):
        start = max(0, timestamp - before)
        end = min(duration, timestamp + after)
        if start >= end:
            continue
        if clips and start <= clips[-1].end:
            last = clips[-1]
            clips[-1] = Clip(last.start, max(last.end, end),
                             tuple(sorted(set(last.reasons) | {reason})), last.cues + ((timestamp, reason),))
        else:
            clips.append(Clip(start, end, (reason,), ((timestamp, reason),)))
    return clips


def validate_detection(track, threshold, player, score, before, after, *, badge=False):
    if track != "auto" and track < 0:
        raise ValueError("Choose a positive audio track number, or use 0 to disable.")
    if not math.isfinite(threshold) or not -90 <= threshold <= 0:
        raise ValueError("Mic threshold must be between -90 and 0 dBFS.")
    if not all(math.isfinite(value) and value >= 0 for value in (before, after)) or after == 0:
        raise ValueError("Lead-in must be nonnegative and follow-through must be positive.")
    player = player.strip()
    score_pattern = re.compile(score, re.IGNORECASE) if score else None
    if not (track or player or score_pattern or badge):
        raise ValueError("Enable the mic, kill feed, KILL badge, or score detector.")
    if (player or score_pattern or badge) and not shutil.which("tesseract"):
        raise RuntimeError("Install Tesseract with English language data for on-screen detection.")
    return player, score_pattern


def scan(path, recording, track, threshold, player, score, before, after, progress=print,
         *, feed=None, diagnostics=None, stop=None, acceleration=VideoAcceleration()):
    badge = feed is not None and feed.badge
    player, score_pattern = validate_detection(track, threshold, player, score, before, after, badge=badge)
    levels = None
    auto = track == "auto"
    if auto:
        try:
            track, levels = detect_mic_track(path, recording, progress)
        except ValueError as error:
            if not (player or score_pattern or badge):
                raise
            progress(f"Mic detection skipped: {error}")
            track = 0
    if track > len(recording.audio):
        raise ValueError(f"Audio track {track} is missing. Recording has {len(recording.audio)} audio track(s).")
    events = []
    if track:
        if levels is None:
            levels = audio_levels(path, track)
        reason = f"Mic peak (track {track})" if auto else "Mic peak"
        events.extend(microphone_events(levels, threshold, recording.duration, reason, progress))
    if player and not (feed and feed.badge_feed_details):
        if diagnostics is not None:
            diagnostics.feed_scanned = True
        killer_only = feed is not None and not feed.any_mention
        green_only = feed is not None and feed.mode == GREEN_PLAYER
        player_pattern = player_name_pattern(player)
        # OCR often reads O as 0 or l as 1; the side check below guards against deaths.
        feed_pattern = player_name_pattern(player, allow_lookalikes=True) if feed else player_pattern
        divider = (feed_divider_x(recording.frame_size, feed.region, feed.divider)
                   if feed and feed.divider is not None else None)
        kills = KillTracker()
        # [kill sample, label or None] for kills whose weapon icon is still being looked for.
        weapon_searches = []
        weapon_events = []

        def find_weapons(frame, killers):
            for search in weapon_searches:
                if search[1] is None:
                    for row, word in killers:
                        search[1] = recognize_weapon(frame, row, feed.weapon_references, feed.mode, killer=word)
                        if search[1]:
                            weapon_events.append((search[0] / 2, f"Weapon: {search[1]}"))
                            break
            weapon_searches[:] = [search for search in weapon_searches
                                  if search[1] is None and kills.sample - search[0] < WEAPON_SEARCH_SAMPLES]

        def feed_matches(rows, frame):
            if feed:
                rows = position_feed_rows(rows, divider)
            lines = {row.text.casefold() for row in rows}
            mentions = {line for line in lines if player_pattern.search(line)}
            sides = set()
            green_name = False
            matches = set()
            lookalikes = set()
            lookalike_rows = set()
            killer_rows = []
            killers = []
            counted = []
            if feed:
                for row in rows:
                    for spelling, side, green, word in row.name_words(feed_pattern):
                        if not player_pattern.fullmatch(spelling):
                            lookalikes.add(spelling.casefold())
                            lookalike_rows.add(row.text.casefold())
                        sides.add(side)
                        green_name |= green
                        if (side == "left" or not killer_only) and (green or not green_only):
                            matches.add(row.text.casefold())
                            # OCR sometimes repeats a name within one line; count each line once.
                            if not any(seen is row for seen in counted):
                                counted.append(row)
                                killer_rows.append((row.text.casefold(), word.middle, feed_victim(row, word)))
                            if side == "left":
                                killers.append((row, word))
            else:
                matches = mentions
            if diagnostics is not None:
                diagnostics.feed_mentions += bool(mentions)
                diagnostics.feed_lookalikes.update(lookalikes)
                diagnostics.feed_left_mentions += "left" in sides
                diagnostics.feed_right_mentions += "right" in sides
                diagnostics.feed_unknown_mentions += "unknown" in sides
                if green_only:
                    diagnostics.feed_green_mentions = (diagnostics.feed_green_mentions or 0) + green_name
                diagnostics.feed_matches += bool(matches)
                relevant = mentions | lookalike_rows
                readable = {row.text.casefold() for row in rows if row.readable} | relevant
                diagnostics.feed_uncertain_rows += len(lines - readable)
                for line in sorted(readable, key=lambda line: line not in relevant):
                    line = line[:160]
                    if len(diagnostics.feed_rows) < 100 or line in diagnostics.feed_rows:
                        diagnostics.feed_rows[line] += 1
            if not feed:
                return matches
            new = kills.update(killer_rows)
            if feed.weapon_references:
                weapon_searches.extend([kills.sample, None] for _ in new)
                if weapon_searches:
                    # The icon is often clearest a second or two after the line appears.
                    find_weapons(frame, killers)
            return new

        def describe_feed(_rows, _frame, new_matches, _timestamp):
            if len(new_matches) > 1:
                yield f"{KILL_COUNT_PREFIX}{len(new_matches)}"

        events.extend(ocr_events(path, feed.region if feed else FEED, "Kill feed", feed_matches,
                                 recording.duration, progress, page_mode="6" if feed else "11",
                                 stop=stop, mode=feed.mode if feed else OCR_MODES[0],
                                 hardware_decode=acceleration.decode,
                                 describe=describe_feed if feed else None))
        events.extend(weapon_events)
    if badge:
        if diagnostics is not None:
            diagnostics.badge_samples = 0
            diagnostics.badge_reference_loaded = feed.skull_reference is not None
            if feed.badge_feed_details:
                diagnostics.badge_feed_matches = 0

        def badge_matches(rows, frame):
            evidence = kill_badge_match(frame, rows, feed.skull_reference)
            if diagnostics is not None:
                diagnostics.badge_score_samples += bool(badge_scores(rows))
                diagnostics.badge_samples += bool(evidence)
                diagnostics.badge_reference_matches += bool(evidence and evidence.startswith("saved skull"))
            return {"KILL"} if evidence else set()

        def describe_target(rows, _frame, _matches, timestamp):
            awards = kill_awards(rows)
            if not awards:
                for seconds in (timestamp, timestamp + .5):
                    if seconds >= recording.duration or (stop is not None and stop.is_set()):
                        break
                    try:
                        _, award_rows = preview_ocr_frame(path, seconds, KILL_AWARD_REGION, KILL_BADGE_MODE, "11")
                        awards = kill_awards(award_rows)
                    except (OSError, RuntimeError, ValueError) as error:
                        progress(f"Could not read awards at {seconds:.2f}s. {error}")
                        break
                    if awards:
                        break
            for award in sorted(awards):
                yield f"Award: {award}"
            target = badge_target(rows)
            kills = badge_kill_count(rows)
            # The game adds badges one after another, so VEHICLE DESTROYED or KILL x2 can
            # appear a moment after the first KILL badge.
            for delay in BADGE_FOLLOW_UP:
                if target or timestamp + delay >= recording.duration or (stop is not None and stop.is_set()):
                    break
                try:
                    _, later, _ = preview_kill_badge(path, timestamp + delay)
                except (OSError, RuntimeError, ValueError):
                    break
                target = badge_target(later)
                kills = max(kills, badge_kill_count(later))
            if "BALLISTIC" in awards:
                yield "Target: Helicopter (BALLISTIC)"
            elif target:
                yield target
            if kills > 1:
                yield f"{KILL_COUNT_PREFIX}{kills}"
            if feed.badge_feed_details:
                progress(f"Checking kill feed near {timestamp:.2f}s…")
                try:
                    details = badge_feed_details(path, recording, timestamp, rows, player, feed, stop)
                except (OSError, RuntimeError, ValueError) as error:
                    progress(f"Could not read feed details at {timestamp:.2f}s. {error}")
                    return
                if diagnostics is not None:
                    diagnostics.badge_feed_matches += bool(details)
                yield from details

        # Use the last source frame at or before each half-second sample.
        events.extend(ocr_events(path, KILL_BADGE_REGION, "KILL badge", badge_matches,
                                 recording.duration, progress, page_mode=KILL_BADGE_PAGE_MODE,
                                 stop=stop, mode=KILL_BADGE_MODE, for_ocr=badge_text_frame, rounding="up",
                                 hardware_decode=acceleration.decode, describe=describe_target))
    if score_pattern:
        def score_matches(rows, _frame):
            text = "\n".join(row.text for row in rows)
            return {"".join(match.group().upper().split()) for match in score_pattern.finditer(text)}

        events.extend(ocr_events(path, SCORE, "Score popup", score_matches,
                                 recording.duration, progress, hardware_decode=acceleration.decode))
    return find_clips(events, recording.duration, before, after)


def loud_fallback(source, recording, feed, before, after, progress, stop):
    if not recording.audio or (stop is not None and stop.is_set()):
        return []
    track, levels = feed.fallback_track, None
    if track == "auto" and len(recording.audio) > 1:
        try:
            track, levels = detect_mic_track(source, recording, progress)
        except ValueError:
            track = 1
    if track == "auto" or track > len(recording.audio):
        track = 1
    progress(f"No kill match. Searching for loud audio on track {track}.")
    if levels is None:
        levels = audio_levels(source, track)
    with closing(levels) if hasattr(levels, "close") else nullcontext(levels) as samples:
        return find_clips(microphone_events(samples, feed.threshold, recording.duration,
                                            f"Loud audio (track {track})", progress, stop=stop),
                          recording.duration, before, after)


# The longest lead-in a stream copy may add before a clip: the distance back to
# the keyframe it has to start on. Recordings with sparser keyframes are re-encoded.
KEYFRAME_COPY_LIMIT = 10.0


def keyframe_before(source, time):
    """The time of the last video keyframe at or before `time`, within the copy limit, or None."""
    try:
        listing = run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals",
                       f"{max(0, time - KEYFRAME_COPY_LIMIT):.3f}%{time + .05:.3f}",
                       "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(source)])
    except (OSError, RuntimeError):
        return None
    best = None
    for line in listing.decode(errors="replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or "K" not in parts[1]:
            continue
        try:
            moment = float(parts[0])
        except ValueError:
            continue
        if time - KEYFRAME_COPY_LIMIT <= moment <= time + .001 and (best is None or moment > best):
            best = moment
    return best


def keyframe_hashes(path, interval):
    """(time, MD5) of each video keyframe packet read from `interval` (ffprobe -read_intervals)."""
    listing = run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", interval,
                   "-show_data_hash", "MD5", "-show_entries", "packet=pts_time,flags,data_hash",
                   "-of", "csv=p=0", str(path)])
    keys = []
    for line in listing.decode(errors="replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 3 and "K" in parts[1]:
            try:
                keys.append((float(parts[0]), parts[2]))
            except ValueError:
                continue
    return keys


def copy_clip(source, clip, encoded, progress=print, *, audio_offset_ms=0):
    """Cut a clip without re-encoding its video, starting at a keyframe before it.

    The picture is the recording's own, at full quality, and the cut takes seconds;
    audio is decoded to FLAC from the same instant. Demuxers do not always seek to
    the keyframe asked for, so the copy's first keyframe is matched by its data to
    the recording's keyframes to learn where it really starts.
    Returns (start, end) in the recording, or None when the clip must be re-encoded.
    """
    if audio_offset_ms:
        return None
    try:
        video = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries",
                                "stream=has_b_frames", "-of", "json", str(source)]))["streams"][0]
    except (IndexError, KeyError, OSError, RuntimeError, ValueError):
        return None
    if int(video.get("has_b_frames") or 0):
        # Reordered frames shift a copy's timestamps by their decoding delay, so it would
        # not line up with the cut. GPU recorders (AMF, NVENC, QuickSync) usually use none.
        return None
    keyframe = keyframe_before(source, clip.start)
    if keyframe is None:
        return None
    encoded.unlink(missing_ok=True)
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", f"{keyframe:.6f}",
               "-noaccurate_seek", "-i", str(source), "-t", f"{clip.end - keyframe:.6f}",
               "-map", "0:V:0", "-map", "0:a?", "-map_chapters", "-1", "-c:v", "copy",
               "-af", "aresample=async=1", *FLAC_ARGS, "-avoid_negative_ts", "make_zero", str(encoded)]
    try:
        run_export(command, "Copying the original video", progress, clip.end - keyframe)
        first = keyframe_hashes(encoded, "%+#1")
        known = dict((digest, time) for time, digest in
                     keyframe_hashes(source, f"{max(0, keyframe - KEYFRAME_COPY_LIMIT):.3f}%{keyframe + .05:.3f}"))
        duration = probe(encoded).duration
    except (OSError, RuntimeError, ValueError) as error:
        encoded.unlink(missing_ok=True)
        progress(f"Copying the original video failed; re-encoding. {str(error).partition(chr(10))[0]}")
        return None
    start = known.get(first[0][1]) if first else None
    if start is None or start > clip.start + .05 or start + duration < clip.end - .2 \
            or clip.start - start > KEYFRAME_COPY_LIMIT:
        encoded.unlink(missing_ok=True)
        progress("The copied video did not line up with the clip; re-encoding it.")
        return None
    return start, start + duration


def cut_clip(source, clip, directory, progress=print, *, audio_offset_ms=0,
             acceleration=VideoAcceleration(), copy=True):
    """Export a clip and return (path, start, end) in the recording. A copied clip
    starts at the keyframe before clip.start and may run a moment past clip.end."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{source.stem}_{round(clip.start * 1000):09d}_{round(clip.end * 1000):09d}"
    if copy:
        with tempfile.TemporaryDirectory(prefix=".quickclip-", dir=directory) as temp:
            encoded = Path(temp) / "clip.mkv"
            span = copy_clip(source, clip, encoded, progress, audio_offset_ms=audio_offset_ms)
            if span is not None:
                return (publish_export(encoded, directory, stem), *span)
    return export_clip(source, clip, directory, progress, audio_offset_ms=audio_offset_ms,
                       acceleration=acceleration), clip.start, clip.end


def export_clip(source, clip, directory, progress=print, *, audio_offset_ms=0,
                acceleration=VideoAcceleration()):
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{source.stem}_{round(clip.start * 1000):09d}_{round(clip.end * 1000):09d}"
    with tempfile.TemporaryDirectory(prefix=".quickclip-", dir=directory) as temp:
        encoded = Path(temp) / "clip.mkv"
        # Seek near the clip, then decode a lead-in before cutting audio and video together.
        seek = max(0, clip.start - 5 - max(0, audio_offset_ms / 1000))
        audio_filter = "aresample=async=1"
        if audio_offset_ms:
            audio_filter += f",asetpts=PTS+({audio_offset_ms}/1000)/TB"
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-filter_threads", "1", "-ss", f"{seek:.3f}"]
        duration = clip.end - clip.start
        streams = ["-i", str(source), "-ss", f"{clip.start - seek:.3f}",
                   "-t", f"{duration:.3f}",
                   "-map", "0:V:0", "-map", "0:a?", "-map_chapters", "-1",
                   # Preserve the recording's frame cadence and audio timestamp gaps.
                   "-fps_mode", "passthrough", "-af", audio_filter,
                   *FLAC_ARGS]
        if acceleration.encode or acceleration.decode:
            video = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "V:0",
                                    "-show_entries", "stream=color_transfer,color_primaries,color_space,color_range",
                                    "-of", "json", str(source)]))["streams"][0]
            if video.get("color_transfer") in HDR_TRANSFERS:
                profile = hdr_colour_profile(video)
                if encode_hdr_amf(command, streams, encoded, progress, acceleration, duration, profile):
                    return publish_export(encoded, directory, stem)
                progress("Using CPU decoding and encoding to preserve HDR colour and bit depth.")
                acceleration = VideoAcceleration()
        encode_video(command, streams, encoded, progress, acceleration, duration)
        return publish_export(encoded, directory, stem)


def encode_video(command, streams, encoded, progress, acceleration, duration):
    radeon = command[:1] + RADEON_DECODE_ARGS + command[1:]
    h264_amf = acceleration.encode and "h264_amf" in ffmpeg_features(shutil.which("ffmpeg") or "ffmpeg", "-encoders")
    if h264_amf:
        amf = ["-c:v", "h264_amf", "-pix_fmt:v", "nv12", "-usage:v", "transcoding", "-quality:v", "quality",
               "-rc:v", "cqp", "-qp_i:v", "18", "-qp_p:v", "20", "-qp_b:v", "22"]
        plans = [(radeon, "Radeon decoding and AMF encoding")] if acceleration.decode else []
        plans.append((command, "CPU decoding and Radeon AMF encoding"))
        for options, description in plans:
            progress(f"Trying {description}…")
            try:
                run_export(options + ["-threads:v", "2"] + streams + amf + [str(encoded)],
                           description, progress, duration)
                return
            except RuntimeError as error:
                encoded.unlink(missing_ok=True)
                detail = str(error).partition("\n")[0]
                progress(f"{description} failed. {detail}")
        progress("Using CPU encoding for this clip.")
    elif acceleration.encode:
        progress("This FFmpeg build lacks h264_amf. Using CPU encoding for SDR video.")
    if acceleration.decode:
        progress("Trying Radeon decoding with CPU encoding…")
        try:
            encode_x264(radeon, streams, encoded, progress, duration)
            return
        except RuntimeError:
            encoded.unlink(missing_ok=True)
            progress("Radeon decoding failed for this export. Retrying with CPU decoding.")
    encode_x264(command, streams, encoded, progress, duration)


def encode_x264(command, streams, encoded, progress, duration):
    streams = streams + ["-c:v", "libx264", "-crf:v", "18"]
    description = "Radeon decoding and CPU encoding (x264)" if "-hwaccel" in command else "CPU encoding (x264)"
    try:
        run_export(command + ["-threads:v", "2"] + streams
                   + ["-threads:v", "2", "-preset:v", "fast", "-x264-params:v",
                      "rc-lookahead=12:lookahead-threads=1", str(encoded)],
                   description, progress, duration)
    except RuntimeError as error:
        if not re.search(r"malloc of size .* failed|cannot allocate memory|out of memory",
                         str(error), re.IGNORECASE):
            raise
        encoded.unlink(missing_ok=True)
        progress("Encoder ran out of memory. Retrying with a lower-memory preset.")
        run_export(command + ["-threads:v", "1"] + streams
                   + ["-threads:v", "1", "-preset:v", "ultrafast", str(encoded)],
                   description, progress, duration)


def publish_export(encoded, directory, stem):
    for suffix in range(10000):
        destination = directory / (stem + (f"_{suffix}" if suffix else "") + encoded.suffix)
        try:
            # Reserve the filename before moving the completed encode into place.
            destination.touch(exist_ok=False)
        except FileExistsError:
            continue
        try:
            encoded.replace(destination)
        except OSError:
            destination.unlink(missing_ok=True)
            raise
        return destination
    raise RuntimeError("Too many exports with the same name.")


def folder_recordings(folder):
    sources = sorted((path for path in folder.iterdir()
                      if path.suffix.lower() in RECORDING_EXTENSIONS and path.is_file()),
                     key=lambda path: path.name.casefold())
    if not sources:
        raise ValueError("No supported recordings found in the selected folder.")
    return sources


def recording_date(path):
    for match in re.finditer(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", path.stem):
        try:
            return date.fromisoformat(match.group())
        except ValueError:
            continue
    return datetime.fromtimestamp(path.stat().st_mtime).date()


def filter_recording_dates(dates, first, last):
    try:
        start = date.fromisoformat(first) if first else None
        end = date.fromisoformat(last) if last else None
    except ValueError as error:
        raise ValueError("Enter recording dates as YYYY-MM-DD.") from error
    if start and end and start > end:
        raise ValueError("The first recording date must be on or before the last date.")
    matches = [path for path, day in dates.items()
               if (start is None or day >= start) and (end is None or day <= end)]
    if not matches:
        raise ValueError("No recordings in that date range.")
    return matches


def clip_preview_frames(source, clip):
    frames = []
    length = clip.end - clip.start
    for position in (.08, .5, .92):
        seconds = clip.start + length * position
        image = preview_frame(source, seconds)
        frames.append((seconds, image))
    return frames


def preview_frame(source, seconds):
    from preview_cache import cached_frame, preview_cache_dir

    def render(path, time):
        return run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{time:.3f}",
                    "-filter_threads", "1", "-threads:v", "1", "-i", str(path),
                    "-map", "0:V:0", "-frames:v", "1",
                    "-vf", "scale=160:90:force_original_aspect_ratio=decrease,"
                           "pad=160:90:(ow-iw)/2:(oh-ih)/2",
                    "-c:v", "ppm", "-f", "image2pipe", "pipe:1"])

    return cached_frame(source, seconds, render, preview_cache_dir(settings_path()))


def prepare_output(sources, output):
    destination = output.resolve()
    if any(source.parent.resolve() == destination for source in sources):
        raise ValueError("Choose a separate output folder so exports are excluded from future scans.")
    output.mkdir(parents=True, exist_ok=True)


def validate_batch(options, *, badge=False):
    validate_detection(*options, badge=badge)
    for program in ("ffmpeg", "ffprobe"):
        if not shutil.which(program):
            raise RuntimeError(f"Install {program} and add it to PATH.")


def scan_recording(source, options, progress, *, feed=None, stop=None, acceleration=VideoAcceleration()):
    result = BatchResult(source, [], [], [])
    if stop is not None and stop.is_set():
        return result
    progress("Reading recording")
    try:
        recording = probe(source)
        result.audio_tracks = len(recording.audio)
        result.clips = scan(source, recording, *options, progress=progress, feed=feed,
                            diagnostics=result if feed else None, stop=stop, acceleration=acceleration)
        if feed and feed.fallback_track and not result.clips:
            result.clips = loud_fallback(source, recording, feed, *options[-2:], progress, stop)
    except (OSError, RuntimeError, ValueError) as error:
        result.errors.append(str(error))
    return result


def process_batch(sources, options, output=None, progress=print, *, audio_offset_ms=0,
                  acceleration=VideoAcceleration()):
    validate_batch(options)
    if output is not None:
        prepare_output(sources, output)
    total = len(sources)
    for index, source in enumerate(sources, 1):
        prefix = f"[{index}/{total}] {source.name}"

        def report(message):
            progress(f"{prefix} · {message}")

        result = scan_recording(source, options, report, acceleration=acceleration)
        if output is not None:
            export_candidates(result, output, report, audio_offset_ms, acceleration)
        yield result


def export_candidates(result, output, progress, audio_offset_ms, acceleration):
    for count, clip in enumerate(result.clips, 1):
        progress(f"Exporting clip {count}/{len(result.clips)} ({clip.start:.2f}–{clip.end:.2f}s)")

        def report(message):
            progress(f"Clip {count}/{len(result.clips)} · {message}")

        try:
            result.exports.append(cut_clip(result.source, clip, output, progress=report,
                                           audio_offset_ms=audio_offset_ms, acceleration=acceleration)[0])
        except (OSError, RuntimeError) as error:
            result.errors.append(f"Clip at {clip.start:.2f}s: {error}")


def montage_segment_info(path):
    info = json.loads(run(["ffprobe", "-v", "error", "-show_entries",
                           "stream=codec_type,codec_name,time_base,width,height,pix_fmt,sample_aspect_ratio,"
                           "channels,channel_layout,sample_rate,sample_fmt,color_space,color_transfer,"
                           "color_primaries,color_range:stream_tags=title,language:format=duration",
                           "-of", "json", str(path)]))
    duration = float(info.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Montage segment needs a readable duration.")
    return info["streams"], duration


def validate_montage_media(path, audio_count, expected_duration, *, tolerance=.15,
                           audio_offset=0, video_frames=None):
    layout, duration = montage_segment_info(path)
    video = [stream for stream in layout if stream["codec_type"] == "video"]
    audio = [stream for stream in layout if stream["codec_type"] == "audio"]
    if len(video) != 1 or len(audio) != audio_count:
        raise ValueError(f"{path.name} needs one video stream and {audio_count} audio stream(s).")
    if abs(duration - expected_duration) > tolerance + abs(audio_offset):
        raise ValueError(f"{path.name} duration is {duration:.3f}s, expected {expected_duration:.3f}s.")
    packets = run(["ffprobe", "-v", "error", "-show_packets", "-show_entries",
                   "packet=stream_index,pts_time,duration_time", "-of", "csv=p=0", str(path)])
    spans = {}
    frames = 0
    for row in csv.reader(packets.decode().splitlines()):
        if len(row) < 3 or not row[0].isdigit() or row[1] == "N/A":
            continue
        index, timestamp = int(row[0]), float(row[1])
        end = timestamp + (0 if row[2] == "N/A" else float(row[2]))
        if index == 0:
            frames += 1
        first, last = spans.get(index, (timestamp, end))
        spans[index] = min(first, timestamp), max(last, end)
    if set(spans) != set(range(1 + audio_count)):
        raise ValueError(f"{path.name} has a stream with no timestamped packets.")
    if video_frames is not None and frames != video_frames:
        raise ValueError(f"{path.name} has {frames} frames, expected {video_frames}.")
    first, last = spans[0]
    if abs(last - first - expected_duration) > tolerance:
        raise ValueError(f"{path.name} video packets do not span the expected duration.")
    for start, end in (spans[index] for index in range(1, audio_count + 1)):
        if max(abs(start - first), abs(end - last)) > tolerance + abs(audio_offset):
            raise ValueError(f"{path.name} has audio outside the expected video timing.")
    run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
         "-threads", "2", "-i", str(path), "-map", "0:v:0", "-map", "0:a?",
         "-f", "null", "-"])
    return layout, duration


def reusable_montage_media(path, audio_count, duration, **kwargs):
    if path.is_file():
        try:
            return validate_montage_media(path, audio_count, duration, **kwargs)
        except (OSError, RuntimeError, ValueError):
            path.unlink(missing_ok=True)
    # A settings edit creates a new job. Reuse matching media from suspended jobs
    # without moving or overwriting files in those jobs.
    checkpoints = path.parent.parent
    if checkpoints.name != MONTAGE_CHECKPOINTS:
        return None
    for other in checkpoints.glob(f"*/{path.name}"):
        if other.parent == path.parent or not (other.parent / "job.json").is_file():
            continue
        try:
            os.link(other, path)
        except OSError:
            continue
        try:
            return validate_montage_media(path, audio_count, duration, **kwargs)
        except (OSError, RuntimeError, ValueError):
            path.unlink(missing_ok=True)
    return None


def compatible_montage_layout(layout, expected):
    if layout == expected[:len(layout)]:
        return True
    if len(layout) != 2 or len(expected) <= 2 or layout[0] != expected[0]:
        return False
    # A single legacy audio track occupies the main audio slot even if its title differs.
    return ({key: value for key, value in layout[1].items() if key != "tags"}
            == {key: value for key, value in expected[1].items() if key != "tags"})


def pad_montage_audio(path, destination, present, expected, progress):
    missing = expected[len(present):]
    if not missing:
        return
    duration = probe(path).duration
    padded = path.with_name("working-" + destination.name)
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path)]
    for stream in missing:
        layout = stream.get("channel_layout") or f'{stream["channels"]}c'
        command += ["-f", "lavfi", "-i", f'anullsrc=r={stream["sample_rate"]}:cl={layout}']
    command += ["-t", f"{duration:.3f}", "-map", "0", "-c", "copy"]
    for input_index, stream in enumerate(missing, 1):
        index = len(present) + input_index - 2
        command += ["-map", f"{input_index}:a:0", f"-c:a:{index}", "flac", f"-frame_size:a:{index}", "4096"]
        if stream.get("sample_fmt"):
            command += [f"-sample_fmt:a:{index}", stream["sample_fmt"]]
    run_export(command + [str(padded)], "Adding missing source audio tracks", progress, duration)
    validate_montage_media(padded, len(expected) - 1, duration)
    padded.replace(destination)


@dataclass
class MontageSegment:
    path: Path
    layout: list[dict]
    duration: float
    result: BatchResult
    clip: Clip = None
    speed: float = 1.0


def audio_slot_order(streams, preferred):
    """Align unique shared titles first, then use the original track positions."""
    titles = [stream.get("tags", {}).get("title", "").casefold().strip() for stream in streams]
    slots = [None] * len(preferred)
    remaining = []
    for index, title in enumerate(titles):
        if title and titles.count(title) == preferred.count(title) == 1:
            slots[preferred.index(title)] = index
        else:
            remaining.append(index)
    for index in remaining:
        slots[index if slots[index] is None else slots.index(None)] = index
    return slots


def montage_audio_settings(segments, reference):
    preferred = [stream.get("tags", {}).get("title", "").casefold().strip() for stream in reference]
    orders = [audio_slot_order(segment.layout[1:], preferred) for segment in segments]
    settings = []
    for index, reference_stream in enumerate(reference):
        present = [segment.layout[order[index] + 1] for segment, order in zip(segments, orders)
                   if order[index] is not None]
        richest = max(present, key=lambda stream: stream["channels"])
        tags = dict(reference_stream.get("tags", {}))
        titles = {stream.get("tags", {}).get("title", "").casefold().strip() for stream in present}
        if len(titles - {""}) > 1:
            tags["title"] = f"Audio track {index + 1}"
        settings.append({
            "channel_layout": richest.get("channel_layout") or f'{richest["channels"]}c',
            "tags": tags,
        })
    return settings, orders


def normalize_montage_segment(path, destination, width, height, audio, order, progress, acceleration,
                              *, hdr=False, retain_hdr=False, hdr_profile=None):
    converted = path.with_name("working-" + destination.name)
    converted.unlink(missing_ok=True)
    duration = probe(path).duration
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "1"]
    streams = ["-i", str(path)]
    silence = {}
    for slot, stream in enumerate(audio):
        if order[slot] is None:
            silence[slot] = len(silence) + 1
            streams += ["-f", "lavfi", "-i", f'anullsrc=r=48000:cl={stream["channel_layout"]}']
    streams += ["-t", f"{duration:.3f}", "-map", "0:V:0", "-map_chapters", "-1"]
    for slot, stream in enumerate(audio):
        index = order[slot]
        streams += ["-map", f"0:a:{index}" if index is not None else f"{silence[slot]}:a:0",
                    f"-channel_layout:a:{slot}", stream["channel_layout"],
                    f"-filter:a:{slot}", "aresample=48000:async=1:first_pts=0,apad"]
    # Fit the display aspect ratio inside the first recording's canvas.
    filters = (f"scale=w='max(2,trunc(min({width},{height}*dar)/2)*2)':"
               f"h='max(2,trunc(min({height},{width}/dar)/2)*2)',"
               f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    if retain_hdr:
        filters += ",format=yuv420p10le"
        if acceleration.encode or acceleration.decode:
            amf_streams = streams + ["-vf", filters, "-fps_mode", "passthrough", *FLAC_ARGS, "-sample_fmt:a", "s32"]
            if hdr_profile is not None and encode_hdr_amf(command, amf_streams, converted, progress, acceleration,
                                                          duration, hdr_profile):
                validate_montage_media(converted, len(audio), duration)
                converted.replace(destination)
                return
            progress("Using CPU decoding and encoding to retain 10-bit HDR.")
            acceleration = VideoAcceleration()
    elif hdr:
        if "zscale" not in ffmpeg_features("ffmpeg", "-filters"):
            raise ValueError("Converting a mixed HDR montage requires the FFmpeg zscale filter.")
        filters += "," + SDR_TONEMAP + ",format=yuv420p," + SDR_TAGS
    else:
        filters += ",format=yuv420p," + SDR_TAGS
    streams += ["-vf", filters, "-fps_mode", "passthrough", *FLAC_ARGS, "-sample_fmt:a", "s32"]
    encode_video(command, streams, converted, progress, acceleration, duration)
    validate_montage_media(converted, len(audio), duration)
    converted.replace(destination)


def scan_kills(sources, player, before, after, progress=print, *,
               workers=DEFAULT_MONTAGE_WORKERS, stop=None, feed=KillFeedOptions(),
               acceleration=VideoAcceleration()):
    if not player.strip() and not feed.badge:
        raise ValueError("Enter your player name to make a kill montage.")
    if workers < 1:
        raise ValueError("Choose at least one montage scan worker.")
    options = (0, feed.threshold, player, "", before, after)
    validate_batch(options, badge=feed.badge)
    if not sources:
        return
    if stop is None:
        stop = Event()

    def scan_file(index, source):
        def report(message):
            progress(f"[{index}/{len(sources)}] {source.name} · {message}")

        return scan_recording(source, options, report, feed=feed, stop=stop, acceleration=acceleration)

    pool = ThreadPoolExecutor(max_workers=min(workers, len(sources)))
    try:
        pending = [pool.submit(scan_file, index, source) for index, source in enumerate(sources, 1)]
        for future in as_completed(pending):
            if stop.is_set():
                break
            yield future.result()
    finally:
        stop.set()
        pool.shutdown(cancel_futures=True)


def save_montage_job(sources, candidates, output, audio_offset_ms, *, output_format="mkv", mic_mix_track=None,
                     style=None, ordered=False, intro=None, transition_overrides=None, speeds=None,
                     music=None, music_volume=25):
    prepare_output(sources, output)
    source_order = {source: index for index, source in enumerate(sources)}
    recordings = []
    sequence = candidates if ordered else sorted(candidates, key=lambda item: source_order[item.source])
    sequence = list(sequence)
    if speeds is not None and len(speeds) != len(sequence):
        raise ValueError("Playback speeds must match the selected clips.")
    for index, result in enumerate(sequence):
        source = result.source.resolve()
        stat = source.stat()
        record = {"path": str(source), "size": stat.st_size, "modified": stat.st_mtime_ns,
                  "clips": [[clip.start, clip.end, clip.reasons, clip.cues] for clip in result.clips]}
        if speeds is not None:
            if speeds[index] not in (.25, .5, .75, 1.0):
                raise ValueError("Choose 0.25×, 0.5×, 0.75×, or normal playback speed.")
            if speeds[index] != 1:
                record["speed"] = speeds[index]
        recordings.append(record)
    settings = {"version": 1, "audio_offset_ms": audio_offset_ms, "recordings": recordings}
    if ordered:
        settings["ordered"] = True
    cuts = len(sequence) + int(intro is not None) - 1
    if transition_overrides is not None:
        if len(transition_overrides) != cuts or any(
                name is not None and name not in TRANSITIONS for name in transition_overrides):
            raise ValueError("Transition choices must match the cuts in this montage.")
        if any(name is not None for name in transition_overrides):
            settings["transition_overrides"] = transition_overrides
    if intro is not None:
        intro = intro.resolve()
        if any(source.resolve() == intro for source in sources):
            raise ValueError("Choose a separate video for the intro, outside the scanned recordings.")
        info = probe(intro)
        stat = intro.stat()
        settings["intro"] = {"path": str(intro), "size": stat.st_size,
                             "modified": stat.st_mtime_ns, "duration": info.duration}
    if music is not None:
        music = music.resolve()
        if not 0 <= music_volume <= 100:
            raise ValueError("Music volume must be between 0 and 100%.")
        media = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(music)]))
        if not any(stream["codec_type"] == "audio" for stream in media["streams"]):
            raise ValueError("Choose a music file with an audio track.")
        stat = music.stat()
        settings["music"] = {"path": str(music), "size": stat.st_size,
                             "modified": stat.st_mtime_ns, "volume": music_volume}
    if output_format != "mkv":
        settings["output_format"] = output_format
    if mic_mix_track is not None:
        settings["mic_mix_track"] = mic_mix_track
    if style is not None and (style.active or any(name not in (None, "None") for name in
                                                 (transition_overrides or ())) or
                              any(record.get("speed", 1) != 1 for record in recordings)):
        settings["style"] = asdict(style)
    # Older plans omit the newly introduced defaults. Keep the original job ID so
    # selecting the same clips can still find its extraction checkpoints.
    if "style" in settings:
        for option in ("slowmo_lead_in", "slowmo_lead_out"):
            if settings["style"][option] == getattr(MontageStyle(), option):
                del settings["style"][option]
    plan = json.dumps(settings, ensure_ascii=False).encode("utf-8")
    directory = output / MONTAGE_CHECKPOINTS / hashlib.sha256(plan).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    job = directory / "job.json"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(plan)
    temporary.replace(job)
    return job


def latest_montage_job(output):
    if output is None:
        return None
    try:
        return max((output / MONTAGE_CHECKPOINTS).glob("*/job.json"),
                   key=lambda path: path.stat().st_mtime_ns, default=None)
    except OSError:
        return None


@contextmanager
def lock_montage_job(directory):
    with (directory / "job.lock").open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            def lock():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def unlock():
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def unlock():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            lock()
        except OSError as error:
            raise RuntimeError("This montage is already running in another QuickClip window.") from error
        try:
            yield
        finally:
            unlock()


def resume_montage_job(job, output, progress=print, *, acceleration=VideoAcceleration(), stop=None):
    with lock_montage_job(job.parent):
        plan = json.loads(job.read_text(encoding="utf-8"))
        if plan.get("version") != 1:
            raise ValueError("This saved montage uses an unsupported format.")
        candidates = []
        speeds = []
        for recording in plan["recordings"]:
            source = Path(recording["path"])
            stat = source.stat()
            if (stat.st_size, stat.st_mtime_ns) != (recording["size"], recording["modified"]):
                raise ValueError(f"{source.name} changed since this montage started. Build a new montage for that recording.")
            clips = [Clip(item[0], item[1], tuple(item[2]),
                          tuple((float(time), str(reason)) for time, reason in (item[3] if len(item) > 3 else ())))
                     for item in recording["clips"]]
            candidates.append(BatchResult(source, clips, [], []))
            speeds.append(recording.get("speed", 1.0))
        intro = plan.get("intro")
        if intro:
            source = Path(intro["path"])
            stat = source.stat()
            if (stat.st_size, stat.st_mtime_ns) != (intro["size"], intro["modified"]):
                raise ValueError(f"Intro video {source.name} changed since this montage started.")
            candidates.insert(0, BatchResult(source, [Clip(0, intro["duration"], ())], [], []))
            speeds.insert(0, 1.0)
        music = plan.get("music")
        if music:
            source = Path(music["path"])
            stat = source.stat()
            if (stat.st_size, stat.st_mtime_ns) != (music["size"], music["modified"]):
                raise ValueError(f"Music file {source.name} changed since this montage started.")
        results, path = write_montage([result.source for result in candidates], candidates, output, progress,
                                     audio_offset_ms=plan["audio_offset_ms"], acceleration=acceleration,
                                     checkpoint=job.parent, stop=stop, output_format=plan.get("output_format", "mkv"),
                                     mic_mix_track=plan.get("mic_mix_track"),
                                     style=MontageStyle(**plan["style"]) if plan.get("style") else None,
                                     ordered=plan.get("ordered", False) or bool(intro),
                                     intro_source=Path(intro["path"]) if intro else None,
                                     transition_overrides=plan.get("transition_overrides"), speeds=speeds,
                                     music=Path(music["path"]) if music else None,
                                     music_volume=music["volume"] if music else 25)
        if path and not any(result.errors for result in results):
            job.unlink()
            for cached in [*job.parent.glob("*.mkv"), *job.parent.glob("styled-*.txt"),
                           job.parent / "montage.mp4", job.parent / "music-mix.mp4",
                           job.parent / "segments.txt"]:
                try:
                    cached.unlink(missing_ok=True)
                except OSError as error:
                    progress(f"Could not remove montage cache file {cached.name}. {error}")
        return results, path


def montage_cache_key(settings):
    return hashlib.sha256(json.dumps([MONTAGE_CACHE_VERSION, settings], sort_keys=True).encode()).hexdigest()[:16]


def mix_montage_music(encoded, staging, music, volume, output_format, progress, stop):
    """Add a looping soundtrack to the default playback track and keep other tracks."""
    if music is None:
        return encoded
    check_montage_pause(stop)
    layout, duration = montage_segment_info(encoded)
    audio_count = sum(stream["codec_type"] == "audio" for stream in layout)
    destination = staging / f"music-mix.{output_format}"
    destination.unlink(missing_ok=True)
    music_filter = (f"[1:a:0]volume={volume / 100:.4f},"
                    "aresample=48000:async=1:first_pts=0,"
                    "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo")
    if audio_count:
        graph = ("[0:a:0]aresample=48000:async=1:first_pts=0,"
                 "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[game];"
                 + music_filter + "[music];[game][music]amix=inputs=2:duration=first:normalize=0,"
                 "alimiter=limit=0.95[mixed]")
    else:
        graph = music_filter + f",atrim=duration={duration:.6f}[mixed]"
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(encoded), "-stream_loop", "-1", "-i", str(music),
               "-filter_complex", graph, "-map", "0:v:0", "-map", "[mixed]"]
    for index in range(1, audio_count):
        command += ["-map", f"0:a:{index}"]
    command += ["-map_metadata", "0", "-c:v", "copy", "-c:a", "copy",
                "-c:a:0", "aac" if output_format == "mp4" else "flac"]
    if output_format == "mp4":
        command += ["-b:a:0", "320k", "-movflags", "+faststart"]
    command += ["-disposition:a:0", "default", "-metadata:s:a:0", "title=Game + music",
                "-t", f"{duration:.6f}", str(destination)]
    progress(f"Mixing music at {volume}%…")
    run_export(command, "Mixing montage music", progress, duration)
    validate_montage_media(destination, max(1, audio_count), duration, tolerance=.2)
    check_montage_pause(stop)
    return destination


def check_montage_pause(stop):
    if stop is not None and stop.is_set():
        raise MontagePaused


def write_montage(sources, candidates, output, progress=print, *, audio_offset_ms=0,
                  acceleration=VideoAcceleration(), checkpoint=None, stop=None,
                  output_format="mkv", mic_mix_track=None, style=None, ordered=False, intro_source=None,
                  transition_overrides=None, speeds=None, music=None, music_volume=25):
    style = style or MontageStyle()
    if output_format not in ("mkv", "mp4"):
        raise ValueError("Choose MKV or MP4 for the montage.")
    if mic_mix_track is not None and mic_mix_track < 1:
        raise ValueError("Enter a positive mic track number for the montage mix, or leave it blank.")
    prepare_output([source for source in sources if source != intro_source], output)
    source_order = {source: index for index, source in enumerate(sources)}
    workspace = nullcontext(checkpoint) if checkpoint else tempfile.TemporaryDirectory(
        prefix=".quickclip-montage-", dir=output)
    with workspace as temp:
        staging = Path(temp)
        if checkpoint:
            notify = progress

            def progress(message):
                if "FFmpeg " in message or "transition" in message:
                    with (staging / "ffmpeg.log").open("a", encoding="utf-8") as log:
                        print(message, file=log)
                notify(message)
        results = []
        segments = []
        for result_index, result in enumerate(candidates):
            results.append(result)
            if not result.clips:
                continue
            try:
                audio_count = len(probe(result.source).audio)
                source_stat = result.source.stat()
                source_video = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "V:0",
                                               "-show_entries", "stream=pix_fmt,color_space,color_transfer,"
                                               "color_primaries,color_range", "-of", "json",
                                               str(result.source)]))["streams"][0]
            except (IndexError, KeyError, OSError, RuntimeError, ValueError) as error:
                result.errors.append(f"{result.source.name} · Reading source streams · {error}")
                continue
            source_hdr = source_video.get("color_transfer") in HDR_TRANSFERS
            source_10bit = source_hdr and "10" in source_video.get("pix_fmt", "")

            def matches_source_hdr(layout):
                video = layout[0]
                return (not source_hdr or
                        (all(source_video.get(key) in (None, "unknown", video.get(key)) for key in
                             ("color_transfer", "color_primaries", "color_space"))
                         and (not source_video.get("color_range") or
                              video.get("color_range") == source_video["color_range"])
                         and (not source_10bit or "10" in video.get("pix_fmt", ""))))

            source_index = source_order[result.source]
            for clip_index, clip in enumerate(result.clips, 1):
                check_montage_pause(stop)
                key_settings = [str(result.source.resolve()), source_stat.st_size,
                                source_stat.st_mtime_ns, clip.start, clip.end, audio_offset_ms]
                if source_hdr:
                    key_settings.append("hdr-10bit-extract")
                key_settings.append("keyframe-copy-v1")
                key = montage_cache_key(key_settings)
                name = f"segment-{source_index:06d}-{clip_index:06d}"
                path = staging / f"{name}-{key}.mkv"
                legacy = staging / f"{name}.mkv"
                label = f"{result.source.name} · Clip {clip_index}/{len(result.clips)} at {clip.start:.2f}s"

                def report(message):
                    progress(f"{label} · {message}")

                # A copied clip starts at the keyframe before the clip; its span is kept beside it.
                span_note = path.with_suffix(".span")
                try:
                    try:
                        cut_start, cut_end = map(float, span_note.read_text(encoding="utf-8").split())
                    except (OSError, ValueError):
                        cut_start, cut_end = clip.start, clip.end
                    expected_duration = cut_end - cut_start
                    timing = {"audio_offset": audio_offset_ms / 1000}
                    cached = reusable_montage_media(path, audio_count, expected_duration, **timing)
                    if cached is not None and not matches_source_hdr(cached[0]):
                        path.unlink()
                        cached = None
                    if cached is None and legacy.is_file() and not source_hdr:
                        try:
                            cached = validate_montage_media(legacy, audio_count, expected_duration, **timing)
                        except (OSError, RuntimeError, ValueError) as error:
                            report(f"Regenerating invalid intermediate. {error}")
                        else:
                            legacy.replace(path)
                    if cached is not None:
                        layout, duration = cached
                        report("Reusing encoded clip.")
                    else:
                        report(f"Exporting {clip.start:.2f}–{clip.end:.2f}s")
                        with tempfile.TemporaryDirectory(prefix=".clip-", dir=staging) as scratch:
                            encoded, cut_start, cut_end = cut_clip(
                                result.source, clip, Path(scratch), progress=report,
                                audio_offset_ms=audio_offset_ms, acceleration=acceleration)
                            copied = (cut_start, cut_end) != (clip.start, clip.end)
                            expected_duration = cut_end - cut_start
                            try:
                                layout, duration = validate_montage_media(encoded, audio_count, expected_duration,
                                                                          **timing)
                            except ValueError as error:
                                if not copied:
                                    raise
                                # The copy did not come out as expected: cut it exactly instead.
                                report(f"Copied clip failed its check ({error}); re-encoding.")
                                encoded.unlink(missing_ok=True)
                                encoded = export_clip(result.source, clip, Path(scratch), progress=report,
                                                      audio_offset_ms=audio_offset_ms, acceleration=acceleration)
                                cut_start, cut_end = clip.start, clip.end
                                expected_duration = cut_end - cut_start
                                layout, duration = validate_montage_media(encoded, audio_count, expected_duration,
                                                                          **timing)
                            if not matches_source_hdr(layout):
                                raise ValueError("The extracted clip lost its HDR colour tags or 10-bit depth.")
                            encoded.replace(path)
                            if (cut_start, cut_end) != (clip.start, clip.end):
                                span_note.write_text(f"{cut_start!r} {cut_end!r}", encoding="utf-8")
                            else:
                                span_note.unlink(missing_ok=True)
                except (OSError, RuntimeError, ValueError) as error:
                    result.errors.append(f"{label} · Extracting intermediate · {error}")
                    continue
                result.exports.append(path)
                if (cut_start, cut_end) != (clip.start, clip.end):
                    # Kill times are measured from the clip start, so it moves to the keyframe.
                    clip = Clip(cut_start, cut_end, clip.reasons, clip.cues)
                segments.append(MontageSegment(path, layout, duration, result, clip,
                                               speeds[result_index] if speeds is not None else 1.0))
        check_montage_pause(stop)
        if not segments or any(result.errors for result in results):
            return results, None
        if not ordered:
            segments.sort(key=lambda segment: source_order[segment.result.source])
        if style.active or any(name not in (None, "None") for name in (transition_overrides or ())) or any(
                segment.speed != 1 for segment in segments):
            return results, styled_montage(segments, staging, output, output_format, mic_mix_track, style,
                                           progress, acceleration, stop, transition_overrides=transition_overrides,
                                           music=music, music_volume=music_volume)
        expected = max((segment.layout for segment in segments), key=len)
        mixed = any(not compatible_montage_layout(segment.layout, expected) for segment in segments)
        audio = expected[1:]
        orders = [()] * len(segments)
        if mixed:
            first_video = segments[0].layout[0]
            width = max(2, first_video["width"] // 2 * 2)
            height = max(2, first_video["height"] // 2 * 2)
            audio, orders = montage_audio_settings(segments, audio)
            progress(f"Converting mixed recordings to a {width}×{height} montage…")
        if mic_mix_track is not None and (len(audio) < 2 or mic_mix_track > len(audio)):
            progress(f"Montage has {len(audio)} audio track(s). Mic mix for track {mic_mix_track} skipped.")
            mic_mix_track = None
        colour_metadata = {(item.layout[0].get("color_transfer"), item.layout[0].get("color_primaries"),
                            item.layout[0].get("color_space"), item.layout[0].get("color_range"))
                           for item in segments}
        retain_hdr = len(colour_metadata) == 1 and next(iter(colour_metadata))[0] in HDR_TRANSFERS
        ready = []
        for index, (segment, order) in enumerate(zip(segments, orders), 1):
            check_montage_pause(stop)
            try:
                if mixed:
                    key = montage_cache_key([width, height, audio, order, retain_hdr])
                    destination = staging / f"ready-{key}-{segment.path.name}"

                    def report(message):
                        progress(f"Converting clip {index}/{len(segments)} · {message}")

                    if reusable_montage_media(destination, len(audio), segment.duration):
                        report("Reusing converted clip.")
                    else:
                        report(segment.result.source.name)
                        normalize_montage_segment(segment.path, destination, width, height, audio,
                                                  order, report, acceleration, retain_hdr=retain_hdr,
                                                  hdr=segment.layout[0].get("color_transfer") in HDR_TRANSFERS,
                                                  hdr_profile=hdr_colour_profile(segment.layout[0])
                                                  if retain_hdr else None)
                elif len(segment.layout) < len(expected):
                    key = montage_cache_key(expected)
                    destination = staging / f"padded-{key}-{segment.path.name}"
                    if not reusable_montage_media(destination, len(expected) - 1, segment.duration):
                        pad_montage_audio(segment.path, destination, segment.layout, expected, progress)
                else:
                    destination = segment.path
                duration = segment.duration if destination == segment.path else montage_segment_info(destination)[1]
            except (OSError, RuntimeError, ValueError) as error:
                segment.result.errors.append(f"{segment.result.source.name} · Clip at {segment.clip.start:.2f}s"
                                             f" · Normalizing intermediate · {error}")
                segment.result.exports.remove(segment.path)
                continue
            ready.append((destination.name, duration))
        check_montage_pause(stop)
        if len(ready) != len(segments):
            return results, None
        total_duration = sum(duration for _, duration in ready)
        progress(f"Joining montage · 0% · {len(ready)} highlight segment(s)")
        manifest = staging / "segments.txt"
        manifest.write_text("".join(f"file '{name}'\n" for name, _ in ready), encoding="ascii")
        encoded = staging / f"montage.{output_format}"
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "concat", "-i", str(manifest), "-map", "0:v:0", "-c:v", "copy"]
        if output_format == "mp4" and segments[0].layout[0].get("codec_name") == "hevc":
            command += ["-tag:v", "hvc1"]       # HEVC that Apple devices and browsers play
        title_keys = ("title", "handler_name") if output_format == "mp4" else ("title",)
        if mic_mix_track is not None:
            mic = mic_mix_track - 1
            other_tracks = [index for index in range(len(audio)) if index != mic]
            main = next((index for index in other_tracks if audio[index].get("tags", {}).get("title", "")
                         .casefold() in ("game", "game audio")), other_tracks[0])
            stereo = "aformat=sample_rates=48000:channel_layouts=stereo"
            command += ["-filter_complex",
                        f"[0:a:{main}]{stereo}[main];[0:a:{mic}]{stereo}[mic];"
                        "[main][mic]amix=inputs=2:duration=longest[mix]",
                        "-map", "[mix]", "-disposition:a:0", "default"]
            for key in title_keys:
                command += ["-metadata:s:a:0", f"{key}=Game + mic"]
        command += ["-map", "0:a?"]
        if output_format == "mp4":
            command += ["-c:a", "aac", "-b:a", "320k"]
        else:
            command += ["-c:a", "copy"]
            if mic_mix_track is not None:
                command += ["-c:a:0", "flac", "-frame_size:a:0", "4096"]
        for index, stream in enumerate(audio, start=int(mic_mix_track is not None)):
            if mic_mix_track is not None:
                command += [f"-disposition:a:{index}", "0"]
            tags = stream.get("tags", {})
            for key in (*title_keys, "language"):
                command += [f"-metadata:s:a:{index}", f"{key}={tags.get('title' if key == 'handler_name' else key, '')}"]
        run_export(command + [str(encoded)], "Joining montage", progress, total_duration)
        validate_montage_media(encoded, len(audio) + int(mic_mix_track is not None), total_duration,
                               tolerance=.15 + len(ready) * .01, audio_offset=audio_offset_ms / 1000)
        encoded = mix_montage_music(encoded, staging, music, music_volume, output_format, progress, stop)
        destination = publish_export(encoded, output, "kill-montage")
        progress(f"Joining montage · 100% · {output_format.upper()} saved")
        return results, destination


TRANSITIONS = ("None", "Flip", "Whip pan", "Zoom punch", "Flash", "Pixelate", "Slide", "Random")
VERTICAL_MODES = ("Off", "9:16 blurred fill", "9:16 centre crop")
VERTICAL_SIZE = (1080, 1920)
# Kills this close together count as one multi-kill for slow motion.
MULTI_KILL_GAP = 3.0
KILL_CUES = ("Kill feed", "KILL badge")
MIC_BEFORE_KILL, MIC_AFTER_KILL = 1.0, 2.5


@dataclass(frozen=True)
class MontageStyle:
    transition: str = "None"
    transition_seconds: float = .4
    vertical: str = "Off"
    slowmo_multikills: bool = False
    slowmo_speed: float = .5
    mic_at_kills: bool = False
    slowmo_lead_in: float = .5
    slowmo_lead_out: float = .85

    def __post_init__(self):
        if self.transition not in TRANSITIONS:
            raise ValueError(f"Choose a transition: {', '.join(TRANSITIONS)}.")
        if self.vertical not in VERTICAL_MODES:
            raise ValueError(f"Choose a vertical mode: {', '.join(VERTICAL_MODES)}.")
        if not .1 <= self.transition_seconds <= 2:
            raise ValueError("Transition length must be between 0.1 and 2 seconds.")
        if not .25 <= self.slowmo_speed < 1:
            raise ValueError("Slow motion speed must be between 0.25 and 1.")
        if any(not 0 <= value <= MULTI_KILL_GAP for value in (self.slowmo_lead_in, self.slowmo_lead_out)):
            raise ValueError("Slow motion lead-in and lead-out must be between 0 and 3 seconds.")

    @property
    def active(self):
        return (self.transition != "None" or self.vertical != "Off"
                or self.slowmo_multikills or self.mic_at_kills)


def clip_kills(clip):
    """Kill times relative to the clip start, each with how many kills the feed showed at once."""
    counts = {}
    for time, reason in clip.cues:
        if reason in KILL_CUES:
            counts.setdefault(time, 1)
        elif reason.startswith(KILL_COUNT_PREFIX):
            counts[time] = max(counts.get(time, 1), int(reason.removeprefix(KILL_COUNT_PREFIX)))
    sources = {}
    for time, reason in clip.cues:
        if reason in KILL_CUES:
            sources.setdefault(time, set()).add(reason)
    events = []
    for time, count in sorted(counts.items()):
        cues = sources.get(time, set())
        if events and time - events[-1][0] <= .5 and cues and events[-1][2] and not cues & events[-1][2]:
            previous, old_count, old_cues = events[-1]
            events[-1] = previous, max(count, old_count), old_cues | cues
        else:
            events.append((time, count, cues))
    return [(time - clip.start, count) for time, count, _ in events]


def is_highlight(clip):
    """A named target, such as a helicopter, or a headshot."""
    return any(reason.startswith("Target: ") or reason.casefold() == "award: headshot" for reason in clip.reasons)


def has_details(clip):
    """Any named weapon, target or award."""
    return any(reason.startswith(("Weapon: ", "Target: ", "Award: ")) for reason in clip.reasons)


def is_long_shot(reason):
    """Vehicle and rocket kills, where the shot can be fired well before the hit."""
    return reason.startswith("Target: ") or reason.casefold() == "weapon: rocket"


def add_long_shot_lead(clip, extra):
    """Start a clip earlier when a vehicle or rocket kill in it needs a longer lead-in."""
    if extra <= 0 or not any(map(is_long_shot, clip.reasons)):
        return clip
    start = clip.start - extra
    if clip.cues:
        # A clip starts its normal lead-in before the first cue. A later vehicle kill may
        # already have enough footage ahead of it. Clips at the start of a file have no more.
        lead = min(time for time, _ in clip.cues) - clip.start
        start = min((time for time, reason in clip.cues if is_long_shot(reason)), default=clip.start + lead)
        start -= lead + extra
    return replace(clip, start=max(0, min(clip.start, start)))


def trim_overlaps(clips):
    """Trim longer lead-ins so one recording's clips, in time order, never repeat footage."""
    trimmed = []
    for clip in clips:
        if trimmed and clip.start < trimmed[-1].end < clip.end:
            clip = replace(clip, start=trimmed[-1].end)
        trimmed.append(clip)
    return trimmed


# Smaller packets can be "nothing changed" frames, which look alike in unrelated recordings.
DUPLICATE_PACKET_BYTES = 1000
# Matching packets needed before two clips count as the same footage.
DUPLICATE_PACKETS = 10


def clip_packets(source, clip):
    """Hashes of the clip's encoded pictures, with their times. Nothing is decoded."""
    entries = ["ffprobe", "-v", "error", "-of", "json"]
    start_time = json.loads(run([*entries, "-show_entries", "format=start_time", str(source)]))
    try:
        offset = float(start_time["format"]["start_time"])
    except (KeyError, ValueError):
        offset = 0
    listing = json.loads(run([
        *entries, "-select_streams", "V:0", "-show_data_hash", "md5",
        "-read_intervals", f"{clip.start + offset:.3f}%{clip.end + offset:.3f}",
        "-show_entries", "packet=pts_time,size,data_hash", str(source)]))
    packets = {}
    for packet in listing.get("packets", ()):
        if "pts_time" in packet and "data_hash" in packet and int(packet["size"]) >= DUPLICATE_PACKET_BYTES:
            # Reading starts at the keyframe before the clip, which is harmless extra to compare.
            packets.setdefault(packet["data_hash"], float(packet["pts_time"]) - offset)
    return packets


def find_duplicates(clips, packets):
    """Map each repeated clip's index to the index of the clip that already shows its kills.

    clips holds (source, clip) pairs and packets the matching clip_packets() results. Copied
    files and overlapping OBS replay saves contain the same encoded pictures, so equal packets
    show both that the footage is the same and how far apart the two timelines are.
    """
    def kill_times(clip):
        return ([time for time, reason in clip.cues if reason in KILL_CUES]
                or [time for time, _ in clip.cues] or [(clip.start + clip.end) / 2])

    def value(index):
        clip = clips[index][1]
        # Prefer the most footage, then the most details, then the earliest in the list.
        return round((clip.end - clip.start) * 2), sum(map(is_long_shot, clip.reasons)), len(clip.reasons), -index

    owners = {}
    duplicates = {}
    for index in sorted(range(len(clips)), key=value, reverse=True):
        source, clip = clips[index]
        offsets = {}
        for digest, time in packets[index].items():
            for other, other_time in owners.get(digest, ()):
                offsets.setdefault(other, []).append(other_time - time)
        for other, shifts in sorted(offsets.items()):
            kept_source, kept = clips[other]
            if kept_source == source or len(shifts) < DUPLICATE_PACKETS:
                continue
            shift = sorted(shifts)[len(shifts) // 2]
            if all(kept.start <= time + shift <= kept.end for time in kill_times(clip)):
                duplicates[index] = other
                break
        else:
            for digest, time in packets[index].items():
                owners.setdefault(digest, []).append((index, time))
    return duplicates


def multi_kill_windows(kills, duration, lead_in=.5, lead_out=.85):
    windows = []
    distinct = {}
    for time, count in kills:
        distinct[time] = max(count, distinct.get(time, 0))
    group = []
    for time, count in sorted(distinct.items()) + [(math.inf, 0)]:
        if group and time - group[-1][0] > MULTI_KILL_GAP:
            if sum(count for _, count in group) >= 2:
                start = max(0, group[0][0] - lead_in)
                end = min(duration, group[-1][0] + lead_out)
                if start < end:
                    windows.append((start, end))
            group = []
        group.append((time, count))
    return windows


def speed_parts(duration, windows, speed, *, entry=0, exit=0):
    """Split the source into adjacent speed intervals, merging any overlap."""
    merged = []
    for start, end in sorted(windows):
        start, end = max(0, start), min(duration, end)
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    parts = []
    position = 0
    for start, end in merged:
        if start > position:
            parts.append((position, start, 1))
        ease_in = entry if start > 0 and end - start > entry + exit else 0
        ease_out = exit if end < duration and end - start > entry + exit else 0
        ramp_speed = (1 + speed) / 2
        if ease_in:
            parts.append((start, start + ease_in, ramp_speed))
        parts.append((start + ease_in, end - ease_out, speed))
        if ease_out:
            parts.append((end - ease_out, end, ramp_speed))
        position = end
    if position < duration:
        parts.append((position, duration, 1))
    return parts


def mic_envelope(kills, ramp=.15):
    terms = [f"max(0,min(1,min((t-{time - MIC_BEFORE_KILL:.3f})/{ramp},({time + MIC_AFTER_KILL:.3f}-t)/{ramp})))"
             for time, _ in kills]
    if not terms:
        return "0"
    expression = terms[0]
    for term in terms[1:]:
        expression = f"max({expression},{term})"
    return expression


def flip_expression(*, bit_depth=8):
    """A card flip: the first clip folds to a vertical line, then the next unfolds from it."""
    black, neutral = 16 << (bit_depth - 8), 128 << (bit_depth - 8)

    def sample(clip, scale):
        x = f"(W/2+(X-W/2)/max({scale},0.001))"
        pixel = f"if(eq(PLANE,0),{clip}0({x},Y),if(eq(PLANE,1),{clip}1({x},Y),{clip}2({x},Y)))"
        return f"if(lt(abs(X-W/2),{scale}*W/2),{pixel},if(eq(PLANE,0),{black},{neutral}))"
    return f"if(gt(P,0.5),{sample('a', '(2*P-1)')},{sample('b', '(1-2*P)')})"


def transition_filter(name, seconds, *, bit_depth=8):
    """Return the xfade options and any filter to apply to the finished transition."""
    xfade = {"Flip": "custom:expr='" + flip_expression(bit_depth=bit_depth) + "'", "Whip pan": "slideleft",
             "Zoom punch": "zoomin", "Flash": "fadewhite", "Pixelate": "pixelize", "Slide": "smoothup"}[name]
    after = ",tmix=frames=5" if name == "Whip pan" else ""
    return f"xfade=transition={xfade}:duration={seconds:.6f}:offset=0{after}"


def render_transition_preview(left_source, left_clip, right_source, right_clip, transition, destination):
    """Render a short visual preview of one cut from the current clip boundaries."""
    if transition not in TRANSITIONS or transition == "Random":
        raise ValueError("Choose a specific transition to preview.")
    length = min(1.0, left_clip.end - left_clip.start, right_clip.end - right_clip.start)
    if length < .15:
        raise ValueError("Both clips need at least 0.15 seconds for a transition preview.")
    gap = min(.4, length / 3) if transition != "None" else 0
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{left_clip.end - length:.6f}", "-t", f"{length:.6f}", "-i", str(left_source),
               "-ss", f"{right_clip.start:.6f}", "-t", f"{length:.6f}", "-i", str(right_source)]
    prep = ("setpts=PTS-STARTPTS,fps=30,scale=640:360:force_original_aspect_ratio=decrease,"
            "pad=640:360:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,settb=AVTB")
    if gap:
        # Show a moment on either side of the effect as well.
        graph = (f"[0:v:0]{prep}[fulla];[1:v:0]{prep}[fullb];"
                 f"[fulla]split=2[before][outa];[fullb]split=2[outb][after];"
                 f"[outa]trim=start={length-gap:.6f}:duration={gap:.6f},setpts=PTS-STARTPTS[a];"
                 f"[outb]trim=duration={gap:.6f},setpts=PTS-STARTPTS[b];"
                 f"[a][b]{transition_filter(transition, gap)},format=yuv420p[effect];"
                 f"[before]trim=duration={length-gap:.6f},setpts=PTS-STARTPTS[pre];"
                 f"[after]trim=start={gap:.6f},setpts=PTS-STARTPTS[post];"
                 "[pre][effect][post]concat=n=3:v=1:a=0[v]")
    else:
        graph = f"[0:v:0]{prep}[a];[1:v:0]{prep}[b];[a][b]concat=n=2:v=1:a=0[v]"
    duration = 2 * length - gap
    destination.parent.mkdir(parents=True, exist_ok=True)
    run_export(command + ["-filter_complex", graph, "-map", "[v]", "-an", "-c:v", "libx264",
                          "-threads:v", "1", "-preset:v", "ultrafast", "-t", f"{duration:.6f}",
                          str(destination)], "Transition preview", lambda _: None, duration)
    return destination


@dataclass
class StyledSegment:
    path: Path
    duration: float
    parts: list
    main: int | None
    mic: int | None
    kills: list
    rate: str
    hdr: bool
    source_duration: float


def styled_streams(segment, index, style, size, start_frame, end_frame, hdr_profile=None):
    """Filters that turn input `index` into a styled [v{index}] and stereo [a{index}]."""
    width, height = size
    video = f"[{index}:v:0]setpts=PTS-STARTPTS,fps={segment.rate},settb=AVTB"
    if style.vertical == "9:16 blurred fill":
        geometry = (f"split=2[bg{index}][fg{index}];"
                    f"[bg{index}]scale={width // 4}:{height // 4}:force_original_aspect_ratio=increase,"
                    f"crop={width // 4}:{height // 4},boxblur=12:2,scale={width}:{height}[bgs{index}];"
                    f"[fg{index}]scale={width}:-2[fgs{index}];[bgs{index}][fgs{index}]overlay=(W-w)/2:(H-h)/2")
    elif style.vertical == "9:16 centre crop":
        geometry = f"scale=-2:{height},crop={width}:{height}"
    else:
        geometry = (f"scale=w='max(2,trunc(min({width},{height}*dar)/2)*2)':"
                    f"h='max(2,trunc(min({height},{width}/dar)/2)*2)',pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    # Keep compatible HDR footage in 10-bit; convert ordinary SDR when needed.
    if hdr_profile is not None:
        tags = ("setparams=range=limited:"
                f"color_primaries={hdr_profile['primaries']}:color_trc={hdr_profile['transfer']}:"
                f"colorspace={hdr_profile['space']}")
        if segment.hdr:
            finish = ",format=yuv420p10le,setsar=1," + tags
        else:
            # Give an SDR intro or clip a 100-nit reference white in the HDR output.
            finish = ("," + SDR_TAGS + ",zscale=t=linear:npl=100,format=gbrpf32le,"
                      f"zscale=p={hdr_profile['primaries']}:t={hdr_profile['transfer']}:"
                      f"m={hdr_profile['space']}:r=tv:npl=100,format=yuv420p10le,setsar=1," + tags)
    else:
        finish = (("," + SDR_TONEMAP) if segment.hdr else "") + ",format=yuv420p,setsar=1," + SDR_TAGS
    fps = float(Fraction(segment.rate))
    # Detailed scaling and tone mapping only need the frames this piece uses.
    trim = (f"tpad=stop_mode=clone:stop={end_frame},"
            f"trim=start_frame={start_frame}:end_frame={end_frame},setpts=PTS-STARTPTS,")
    graph = []
    head = video
    audio = (f"[{index}:a:{segment.main}]" if segment.main is not None
             else f"anullsrc=r=48000:cl=stereo,atrim=duration={segment.source_duration:.3f}[silence{index}];[silence{index}]")
    audio += "aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    if segment.mic is not None:
        envelope = mic_envelope(segment.kills) if style.mic_at_kills else "1"
        graph.append(f"[{index}:a:{segment.mic}]aresample=48000:async=1:first_pts=0,"
                     f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                     f"volume='{envelope}':eval=frame[mic{index}]")
        audio += f"[game{index}];[game{index}][mic{index}]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:latency=1"
    if any(speed != 1 for _, _, speed in segment.parts):
        graph.append(head + f",split={len(segment.parts)}" + "".join(f"[vp{index}_{n}]" for n in range(len(segment.parts))))
        graph.append(audio + f",asplit={len(segment.parts)}" + "".join(f"[ap{index}_{n}]" for n in range(len(segment.parts))))
        video_pieces, audio_pieces = [], []
        for n, (start, end, speed) in enumerate(segment.parts):
            length = round((end - start) * fps / speed) / fps
            video_pieces.append(f"[vq{index}_{n}]")
            audio_pieces.append(f"[aq{index}_{n}]")
            start_frame, stop_frame = round(start * fps), round(end * fps)
            frames = round(length * fps)
            graph.append(f"[vp{index}_{n}]trim=start_frame={start_frame}:end_frame={stop_frame},"
                         f"setpts=(PTS-STARTPTS)/{speed},fps={segment.rate},"
                         f"tpad=stop_mode=clone:stop={frames},trim=end_frame={frames}"
                         + video_pieces[-1])
            tempo = "" if speed == 1 else "," + audio_tempo(speed)
            graph.append(f"[ap{index}_{n}]atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS"
                         + tempo + f",apad,atrim=duration={length:.6f}" + audio_pieces[-1])
        graph.append("".join(video_pieces) + f"concat=n={len(segment.parts)}:v=1:a=0[vs{index}]")
        graph.append("".join(audio_pieces) + f"concat=n={len(segment.parts)}:v=0:a=1[a{index}]")
        graph.append(f"[vs{index}]fps={segment.rate}," + trim + geometry + finish + f"[v{index}]")
    else:
        graph.append(head + "," + trim + geometry + finish + f"[v{index}]")
        graph.append(audio + f",apad,atrim=duration={segment.duration:.6f}[a{index}]")
    return graph


def montage_transitions(transition, count, seed):
    if transition != "Random":
        return [transition] * count
    names = [name for name in TRANSITIONS if name not in ("None", "Random")]
    Random(seed).shuffle(names)
    return [names[index % len(names)] for index in range(count)]


class HDRAMFEncodeFailed(RuntimeError):
    """The entire styled montage must be rerendered with one CPU encoder."""


def styled_montage(segments, staging, output, output_format, mic_mix_track, style, progress, acceleration, stop,
                   *, transition_overrides=None, music=None, music_volume=25):
    try:
        return _styled_montage_once(segments, staging, output, output_format, mic_mix_track, style,
                                    progress, acceleration, stop, transition_overrides=transition_overrides,
                                    music=music, music_volume=music_volume)
    except HDRAMFEncodeFailed as error:
        progress(f"Radeon 10-bit HEVC encoding failed ({error}). Retrying all montage pieces on the CPU.")
        return _styled_montage_once(segments, staging, output, output_format, mic_mix_track, style,
                                    progress, VideoAcceleration(), stop, transition_overrides=transition_overrides,
                                    music=music, music_volume=music_volume)


def _styled_montage_once(segments, staging, output, output_format, mic_mix_track, style, progress, acceleration, stop,
                         *, transition_overrides=None, music=None, music_volume=25):
    """Build a montage with transitions, slow motion, vertical framing and a mic mix.

    Each clip body and each transition is encoded on its own, then the pieces are joined
    without re-encoding, so the work grows only with the number of clips.
    """
    if style.mic_at_kills and mic_mix_track is None:
        raise ValueError("Choose the mic track to mix in at kill time.")
    can_tonemap = "zscale" in ffmpeg_features("ffmpeg", "-filters")
    styled = []
    for segment in segments:
        streams, duration = segment.layout, segment.duration
        video = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries",
                                "stream=width,height,avg_frame_rate,r_frame_rate,color_transfer",
                                "-of", "json", str(segment.path)]))["streams"][0]
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        titles = [stream.get("tags", {}).get("title", "").casefold().strip() for stream in audio]
        mic = (mic_mix_track - 1 if len(audio) > 1 and mic_mix_track is not None
               and mic_mix_track <= len(audio) else None)
        others = [index for index in range(len(audio)) if index != mic]
        main = next((index for index in others if titles[index] in ("game", "game audio")),
                    others[0] if others else None)
        kills = clip_kills(segment.clip)
        windows = multi_kill_windows(kills, duration, style.slowmo_lead_in,
                                     style.slowmo_lead_out) if style.slowmo_multikills else []
        rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "60"
        if rate in ("0/0", "0"):
            rate = "60"
        if styled:
            rate = styled[0].rate
        fps = float(Fraction(rate))
        # Keep source cuts on frame boundaries so each part has a picture to retime.
        duration = max(1, round(duration * fps)) / fps
        windows = [(round(start * fps) / fps, round(end * fps) / fps) for start, end in windows]
        entry, exit = (int(min(.2, lead) * fps) / fps
                       for lead in (style.slowmo_lead_in, style.slowmo_lead_out))
        parts = [(start, end, speed * segment.speed) for start, end, speed in
                 speed_parts(duration, windows, style.slowmo_speed, entry=entry, exit=exit)]
        frames = sum(round((end - start) * fps / speed) for start, end, speed in parts)
        styled.append(StyledSegment(segment.path, frames / fps, parts,
                                    main, mic, kills, rate,
                                    video.get("color_transfer") in HDR_TRANSFERS, duration))
        if len(styled) == 1:
            first = video
    colour_profiles = [segment.layout[0] for segment in segments]
    hdr_colours = [video for video in colour_profiles if video.get("color_transfer") in HDR_TRANSFERS]
    hdr_profile = None
    ordinary_sdr = all(video.get("color_transfer") in (None, "bt709")
                       and video.get("color_primaries") in (None, "bt709")
                       and video.get("color_space") in (None, "bt709")
                       and video.get("color_range", "tv") == "tv"
                       for video in colour_profiles if video.get("color_transfer") not in HDR_TRANSFERS)
    if hdr_colours and ordinary_sdr and all(video.get("color_primaries") and video.get("color_space")
                                           and video.get("color_range", "tv") == "tv"
                                           for video in hdr_colours):
        colours = {(video["color_transfer"], video["color_primaries"], video["color_space"])
                   for video in hdr_colours}
        if len(colours) == 1 and (len(hdr_colours) == len(colour_profiles) or can_tonemap):
            transfer, primaries, space = colours.pop()
            hdr_profile = {"transfer": transfer, "primaries": primaries, "space": space}
    if hdr_profile is None and not can_tonemap and any(item.hdr for item in styled):
        raise ValueError("Mixed HDR and SDR montage clips need an FFmpeg build with the zscale filter.")
    if hdr_profile is not None:
        progress(f"Preserving 10-bit HDR ({hdr_profile['transfer']}) in the styled montage.")
        if len(hdr_colours) != len(colour_profiles):
            progress("Converting SDR intro or clips into the montage's HDR colour space.")
        reason = hevc_amf_hdr_unavailable() if acceleration.encode else None
        hdr_encoder = "amf" if acceleration.encode and reason is None else "cpu"
        if hdr_encoder == "amf":
            progress("Trying Radeon HEVC Main10 encoding for HDR montage pieces.")
        else:
            if acceleration.encode:
                progress(f"Radeon HDR encoding skipped: {reason}. Using CPU encoding for HDR.")
            acceleration = VideoAcceleration()
    elif any(item.hdr for item in styled):
        progress("Clips use incompatible colour profiles; tone mapping this montage to SDR.")
    if hdr_profile is None:
        hdr_encoder = None
    reference = hdr_colours[0] if hdr_profile is not None else first
    size = VERTICAL_SIZE if style.vertical != "Off" else (max(2, reference["width"] // 2 * 2),
                                                        max(2, reference["height"] // 2 * 2))
    fps = float(Fraction(styled[0].rate))
    if style.transition == "Random":
        plan_key = montage_cache_key([item.path.name for item in styled])
        plan_path = staging / f"transitions-{plan_key}.json"
        if plan_path.is_file():
            names = json.loads(plan_path.read_text(encoding="utf-8"))
        else:
            # Reconstruct the deterministic selection used by pre-plan saved jobs.
            seed = ":".join(item.path.name.rsplit("-", 1)[0] + ".mkv" for item in styled)
            names = montage_transitions(style.transition, len(styled) - 1, seed)
            working_plan = plan_path.with_suffix(".tmp")
            working_plan.write_text(json.dumps(names), encoding="utf-8")
            working_plan.replace(plan_path)
    else:
        names = [style.transition] * (len(styled) - 1)
    if transition_overrides is not None:
        if len(transition_overrides) != len(styled) - 1:
            raise ValueError("Transition choices no longer match the montage clips.")
        random_names = montage_transitions("Random", len(styled) - 1,
                                           ":".join(item.path.name for item in styled))
        names = [random_names[index] if choice == "Random" else choice
                 for index, override in enumerate(transition_overrides)
                 for choice in [names[index] if override is None else override]]
    gaps = [0 if name == "None" else min(round(style.transition_seconds * fps),
             int(min(styled[index].duration, styled[index + 1].duration) * fps / 3)) / fps
            for index, name in enumerate(names)]
    piece_keys = []
    pieces = []
    total = sum(item.duration for item in styled) - sum(gaps)

    def encode_piece(name, inputs, graph, label, duration):
        key_settings = [[path.name for path in inputs], graph, round(duration, 6)]
        if hdr_encoder is not None:
            key_settings.append(f"hdr-{hdr_encoder}-v1")
        key = montage_cache_key(key_settings)
        destination = staging / f"styled-{key}-{name}.mkv"
        piece_keys.append(key)
        pieces.append(destination)
        checks = {"video_frames": round(duration * fps), "tolerance": max(1.5 / fps, .04)}
        cached = reusable_montage_media(destination, 1, duration, **checks)
        if cached:
            video = cached[0][0]
            if hdr_profile is None or (video.get("codec_name") == ("hevc" if hdr_encoder == "amf" else "h264")
                                       and video.get("pix_fmt") == "yuv420p10le"
                                       and video.get("color_transfer") == hdr_profile["transfer"]
                                       and video.get("color_primaries") == hdr_profile["primaries"]
                                       and video.get("color_space") == hdr_profile["space"]
                                       and video.get("color_range") == "tv"):
                progress(f"{label} · Reusing encoded piece.")
                return
            destination.unlink()
        check_montage_pause(stop)
        working = staging / f"working-{destination.name}"
        working.unlink(missing_ok=True)
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "2"]
        streams = []
        for index, path in enumerate(inputs):
            if index:
                streams += ["-threads:v", "2"]
            streams += ["-i", str(path)]
        streams += ["-filter_complex_threads", "2", "-filter_complex", ";".join(graph),
                    "-map", "[vout]", "-map", "[aout]", "-t", f"{duration:.6f}", *FLAC_ARGS,
                    "-sample_fmt:a", "s32"]
        if hdr_profile is None:
            streams += ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                        "-color_range", "tv"]
        else:
            streams += ["-pix_fmt:v", "p010le" if hdr_encoder == "amf" else "yuv420p10le",
                        "-colorspace", hdr_profile["space"],
                        "-color_primaries", hdr_profile["primaries"], "-color_trc", hdr_profile["transfer"],
                        "-color_range", "tv"]
        try:
            if hdr_encoder == "amf":
                plans = ([(command[:1] + RADEON_DECODE_ARGS + command[1:], True)] if acceleration.decode else [])
                plans += [(command, True), (command, False)]
                for attempt, (options, main10) in enumerate(plans):
                    if attempt:
                        working.unlink(missing_ok=True)
                    try:
                        run_export(options + ["-threads:v", "2"] + streams
                                   + hevc_amf_hdr_args(hdr_profile, main10_profile=main10) + [str(working)],
                                   "Radeon HEVC Main10 encoding", lambda message: progress(f"{label} · {message}"),
                                   duration)
                        break
                    except RuntimeError as error:
                        if attempt == len(plans) - 1:
                            raise
                        progress(f"{label} · Radeon attempt {attempt + 1} failed "
                                 f"({str(error).partition(chr(10))[0]}); trying again.")
            else:
                encode_video(command, streams, working, lambda message: progress(f"{label} · {message}"),
                             acceleration, duration)
            if hdr_encoder == "amf":
                stamp_hevc_colour(working, hdr_profile, lambda message: progress(f"{label} · {message}"))
            layout, _ = validate_montage_media(working, 1, duration, **checks)
            if hdr_profile is not None and (layout[0].get("codec_name") !=
                                            ("hevc" if hdr_encoder == "amf" else "h264")
                                            or layout[0].get("pix_fmt") != "yuv420p10le"
                                            or layout[0].get("color_transfer") != hdr_profile["transfer"]
                                            or layout[0].get("color_primaries") != hdr_profile["primaries"]
                                            or layout[0].get("color_space") != hdr_profile["space"]
                                            or layout[0].get("color_range") != "tv"):
                raise ValueError(f"The encoder did not retain 10-bit HDR and its colour tags: {layout[0]}.")
        except (OSError, RuntimeError, ValueError) as error:
            working.unlink(missing_ok=True)
            if hdr_encoder == "amf":
                raise HDRAMFEncodeFailed(f"{label} · {error}") from error
            raise RuntimeError(f"{label} · {error}") from error
        working.replace(destination)

    for index, item in enumerate(styled):
        head = gaps[index - 1] if index > 0 else 0
        tail = gaps[index] if index < len(styled) - 1 else 0
        source_label = f"{segments[index].result.source.name} at {segments[index].clip.start:.2f}s"
        head_frame, tail_frame = round(head * fps), round((item.duration - tail) * fps)
        graph = styled_streams(item, 0, style, size, head_frame, tail_frame, hdr_profile)
        graph.append("[v0]null[vout]")
        graph.append(f"[a0]atrim=start={head:.6f}:end={item.duration - tail:.6f},asetpts=PTS-STARTPTS[aout]")
        encode_piece(f"{index:04d}-body", [item.path], graph, f"Styling clip {index + 1}/{len(styled)} · {source_label}",
                     item.duration - head - tail)
        if tail:
            following = styled[index + 1]
            name = names[index]
            gap = tail
            gap_frames = round(gap * fps)
            graph = styled_streams(item, 0, style, size, tail_frame, tail_frame + gap_frames, hdr_profile)
            graph += styled_streams(following, 1, style, size, 0, gap_frames, hdr_profile)
            working_format = "yuv444p10le" if hdr_profile is not None else "yuv444p"
            pixel_format = "yuv420p10le" if hdr_profile is not None else "yuv420p"
            graph.append(f"[v0]format={working_format},settb=1/({item.rate})[va]")
            graph.append(f"[v1]format={working_format},settb=1/({item.rate})[vb]")
            transition_tags = (",setparams=range=limited:"
                               f"color_primaries={hdr_profile['primaries']}:color_trc={hdr_profile['transfer']}:"
                               f"colorspace={hdr_profile['space']}") if hdr_profile is not None else ""
            graph.append(f"[va][vb]{transition_filter(name, gap, bit_depth=10 if hdr_profile else 8)},"
                         f"format={pixel_format},trim=end_frame={gap_frames}{transition_tags}[vout]")
            graph.append(f"[a0]atrim=start={item.duration - gap:.6f},asetpts=PTS-STARTPTS[aa]")
            graph.append(f"[a1]atrim=end={gap:.6f},asetpts=PTS-STARTPTS[ab]")
            graph.append(f"[aa][ab]acrossfade=d={gap:.6f}:c1=tri:c2=tri[aout]")
            encode_piece(f"{index:04d}-transition", [item.path, following.path], graph,
                         f"{name} transition {index + 1}/{len(styled) - 1} · {source_label} → "
                         f"{segments[index + 1].result.source.name} at {segments[index + 1].clip.start:.2f}s", gap)
    check_montage_pause(stop)
    progress(f"Joining montage · 0% · {len(styled)} highlight segment(s)")
    manifest = staging / f"styled-{montage_cache_key(piece_keys)}.txt"
    manifest.write_text("".join(f"file '{path.name}'\n" for path in pieces), encoding="utf-8")
    encoded = staging / f"montage.{output_format}"
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "concat", "-safe", "0", "-i", str(manifest), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy"]
    command += ["-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart"] if output_format == "mp4" else ["-c:a", "copy"]
    if hdr_encoder == "amf" and output_format == "mp4":
        command += ["-tag:v", "hvc1"]
    title = "Game + mic" if any(item.mic is not None for item in styled) else "Game"
    for key_name in (("title", "handler_name") if output_format == "mp4" else ("title",)):
        command += ["-metadata:s:a:0", f"{key_name}={title}"]
    try:
        run_export(command + [str(encoded)], "Joining montage", progress, total)
        layout, _ = validate_montage_media(encoded, 1, total, tolerance=.15 + len(pieces) * .01,
                                           video_frames=round(total * fps))
        if hdr_encoder == "amf" and (layout[0].get("codec_name") != "hevc"
                                     or layout[0].get("pix_fmt") != "yuv420p10le"
                                     or layout[0].get("color_transfer") != hdr_profile["transfer"]
                                     or layout[0].get("color_primaries") != hdr_profile["primaries"]
                                     or layout[0].get("color_space") != hdr_profile["space"]
                                     or layout[0].get("color_range") != "tv"):
            raise ValueError("Joined Radeon montage lost its 10-bit HDR format or colour tags.")
    except (OSError, RuntimeError, ValueError) as error:
        if hdr_encoder == "amf":
            encoded.unlink(missing_ok=True)
            raise HDRAMFEncodeFailed(f"Joining montage · {error}") from error
        raise
    encoded = mix_montage_music(encoded, staging, music, music_volume, output_format, progress, stop)
    destination = publish_export(encoded, output, "kill-montage-vertical" if style.vertical != "Off" else "kill-montage")
    progress(f"Joining montage · 100% · {output_format.upper()} saved")
    return destination


def progress_log_path():
    """QuickClip's progress log, next to its settings."""
    return settings_path().with_name("quickclip.log")


def log_progress(message):
    """Keep every progress line, so a reason shown for a moment can be read later."""
    path = progress_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > 2_000_000:
            path.replace(path.with_suffix(".old.log"))
        with path.open("a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")
    except OSError:
        pass


def settings_path():
    """Where the desktop app keeps its settings, including saved weapon icons."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "QuickClip" / "settings.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "quickclip" / "settings.json"


def load_weapon_references(path):
    try:
        values = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    references = []
    for item in values.get("weapon_references", ()) if isinstance(values, dict) else ():
        try:
            references.append(WeaponReference(item["label"], item["mode"], tuple(item["box"]), tuple(item["pixels"])))
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(references)


PRESETS = Path(__file__).resolve().with_name("presets")


def load_presets():
    """Built-in game presets: feed area, OCR treatment, montage cue and weapon icons."""
    presets = {}
    for path in sorted(PRESETS.glob("*.json")):
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
            references = tuple(WeaponReference(item["label"], item["mode"], tuple(item["box"]), tuple(item["pixels"]))
                               for item in values.get("weapon_references", ()))
            parse_feed_region(values["feed_region"])
            if values["feed_mode"] not in OCR_MODES:
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        presets[path.stem] = {**values, "weapon_references": references}
    return presets


def merge_weapon_references(saved, extra):
    """Add extra icons, keeping a saved icon with the same label and treatment instead."""
    have = {(reference.label.casefold(), reference.mode) for reference in saved}
    return tuple(saved) + tuple(reference for reference in extra if (reference.label.casefold(), reference.mode) not in have)


def parse_weapon_filter(text):
    """Comma-separated weapon labels, compared without regard to case."""
    return frozenset(label.strip().casefold() for label in text.split(",") if label.strip())


def clip_weapons(clip):
    """Weapon labels and awards such as HEADSHOT, so either can pick clips for a montage."""
    return {reason.split(": ", 1)[1].casefold() for reason in clip.reasons
            if reason.startswith(("Weapon: ", "Award: "))}


def matches_weapons(clip, wanted):
    return not wanted or bool(clip_weapons(clip) & wanted)


def only_weapons(candidates, wanted):
    """Keep only clips with one of the wanted weapons."""
    for result in candidates:
        if wanted:
            result.clips = [clip for clip in result.clips if matches_weapons(clip, wanted)]
        yield result


def kill_montage(sources, player, before, after, output, progress=print, *,
                 audio_offset_ms=0, workers=DEFAULT_MONTAGE_WORKERS, feed=KillFeedOptions(),
                 acceleration=VideoAcceleration(), output_format="mkv", mic_mix_track=None, style=None,
                 weapons=frozenset()):
    with closing(scan_kills(sources, player, before, after, progress, workers=workers,
                            feed=feed, acceleration=acceleration)) as candidates:
        return write_montage(sources, only_weapons(candidates, weapons), output, progress, audio_offset_ms=audio_offset_ms,
                             acceleration=acceleration, output_format=output_format, mic_mix_track=mic_mix_track,
                             style=style)


def parse_mic_track(value):
    if value.lower() == "auto":
        return "auto"
    try:
        return int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("use auto, 0 (off), or a 1-based track number") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path, nargs="?", help="Recording or folder. Omit to open the desktop app.")
    parser.add_argument("--mic-track", type=parse_mic_track,
                        help="auto, 0 (off), or a 1-based track number. Defaults to auto without OCR.")
    parser.add_argument("--threshold", type=float, default=-18, help="Mic RMS threshold in dBFS.")
    parser.add_argument("--player", default="", help="Enable kill-feed OCR for this name.")
    parser.add_argument("--score", action="store_true", help="Enable score popup OCR.")
    parser.add_argument("--score-pattern", help="Custom score regex, also enables score OCR.")
    parser.add_argument("--before", type=float, help="Seconds before each cue (10; 3 for montage).")
    parser.add_argument("--after", type=float, help="Seconds after each cue (6; 2 for montage).")
    parser.add_argument("--output", type=Path, help="Export every candidate here. Omit to list candidates.")
    parser.add_argument("--files", type=int, metavar="N",
                        help="Process only the first N recordings in a folder, sorted by filename.")
    parser.add_argument("--from-date", default="", metavar="YYYY-MM-DD", help="First recording date to include.")
    parser.add_argument("--to-date", default="", metavar="YYYY-MM-DD", help="Last recording date to include.")
    parser.add_argument("--kill-montage", action="store_true",
                        help="Join kill matches into one file. Requires --output and either --player or --kill-badge.")
    parser.add_argument("--montage-format", choices=("mkv", "mp4"),
                        help="Container for the joined montage (default: mkv).")
    parser.add_argument("--mix-mic-track", type=int, metavar="N",
                        help="Add 1-based audio track N to the default montage playback mix.")
    parser.add_argument("--transition", choices=[name.lower().replace(" ", "-") for name in TRANSITIONS],
                        default="none", help="Montage transition between clips.")
    parser.add_argument("--vertical", choices=("off", "blur", "crop"), default="off",
                        help="Make a 9:16 montage for TikTok/Shorts: blurred fill or centre crop.")
    parser.add_argument("--slowmo-multikills", action="store_true",
                        help="Play multi-kills at half speed in the montage.")
    parser.add_argument("--mic-at-kills", action="store_true",
                        help="With --mix-mic-track, mix the mic in only around each kill.")
    parser.add_argument("--settings", type=Path, metavar="FILE",
                        help="Desktop settings file to read saved weapon icons from (default: the app's own).")
    parser.add_argument("--only-weapon", action="append", default=[], metavar="LABEL",
                        help="Montage only kills with this saved weapon label, such as Rocket. Repeat for more.")
    parser.add_argument("--kill-badge", action="store_true",
                        help="Detect Battlefield's on-screen KILL label in montage mode. Omit --player for badge only.")
    parser.add_argument("--badge-feed-details", action="store_true",
                        help="Scan for kill badges, then read the kill feed around each hit in montage mode.")
    parser.add_argument("--workers", type=int, default=DEFAULT_MONTAGE_WORKERS,
                        help=f"Recordings to scan at once in montage mode (default {DEFAULT_MONTAGE_WORKERS}).")
    parser.add_argument("--preset", choices=sorted(load_presets()),
                        help="Game preset for the kill-feed area, text treatment and weapon icons, such as battlefield6.")
    parser.add_argument("--feed-region", metavar="L,T,W,H",
                        help="Montage kill-feed crop as percentages of the full frame.")
    parser.add_argument("--feed-divider", metavar="PERCENT",
                        help="Use a fixed split measured from the left edge of the crop. Defaults to per-row detection.")
    parser.add_argument("--feed-text-mode", choices=OCR_MODE_ARGS,
                        help="Image treatment used on the montage kill-feed crop.")
    parser.add_argument("--any-feed-mention", action="store_true",
                        help="Include any OCR line mentioning the player in a montage, including deaths.")
    parser.add_argument("--montage-audio-fallback", action="store_true",
                        help="Find loud audio in recordings with no kill-feed matches.")
    parser.add_argument("--show-feed", action="store_true",
                        help="Print the most common OCR rows from each montage recording.")
    parser.add_argument("--audio-offset-ms", type=int, default=0,
                        help="Shift all exported audio tracks. Negative brings audio earlier; positive delays it.")
    parser.add_argument("--radeon-encode", action="store_true",
                        help="Try AMD AMF hardware encoding for exports.")
    parser.add_argument("--radeon-decode", action="store_true",
                        help="Try Radeon D3D11VA decoding for OCR and exports on Windows.")
    args = parser.parse_args()
    preset = load_presets()[args.preset] if args.preset else {}
    if args.feed_region is None:
        args.feed_region = preset.get("feed_region", "58,0,42,30")
    if args.feed_text_mode is None:
        args.feed_text_mode = next((key for key, mode in OCR_MODE_ARGS.items() if mode == preset.get("feed_mode")),
                                   "grayscale")
    is_folder = args.recording is not None and args.recording.is_dir()
    if args.files is not None and (args.files < 1 or not is_folder):
        parser.error("--files requires a folder and a positive whole number.")
    if args.badge_feed_details and not args.kill_montage:
        parser.error("--badge-feed-details requires --kill-montage.")
    if (args.montage_format or args.mix_mic_track is not None) and not args.kill_montage:
        parser.error("--montage-format and --mix-mic-track require --kill-montage.")
    if args.mix_mic_track is not None and args.mix_mic_track < 1:
        parser.error("--mix-mic-track requires a positive track number.")
    style = MontageStyle(
        transition=next(name for name in TRANSITIONS if name.lower().replace(" ", "-") == args.transition),
        vertical={"off": "Off", "blur": VERTICAL_MODES[1], "crop": VERTICAL_MODES[2]}[args.vertical],
        slowmo_multikills=args.slowmo_multikills, mic_at_kills=args.mic_at_kills)
    if style.active and not args.kill_montage:
        parser.error("--transition, --vertical, --slowmo-multikills and --mic-at-kills require --kill-montage.")
    if args.mic_at_kills and args.mix_mic_track is None:
        parser.error("--mic-at-kills requires --mix-mic-track.")
    if args.recording is None:
        from desktop import launch
        launch()
        return
    try:
        acceleration = resolve_video_acceleration(VideoAcceleration(args.radeon_encode, args.radeon_decode))
        sources = folder_recordings(args.recording) if is_folder else [args.recording]
        if args.from_date or args.to_date:
            sources = filter_recording_dates({path: recording_date(path) for path in sources},
                                             args.from_date, args.to_date)
        if args.files is not None:
            sources = sources[:args.files]
        before = args.before if args.before is not None else (3 if args.kill_montage else 10)
        after = args.after if args.after is not None else (2 if args.kill_montage else 6)
        if args.kill_montage:
            if args.output is None:
                raise ValueError("--kill-montage requires an output folder.")
            fallback_track = (args.mic_track if args.mic_track else "auto") if args.montage_audio_fallback else 0
            badge = args.kill_badge or args.badge_feed_details
            validate_detection(fallback_track, args.threshold, args.player, "", before, after, badge=badge)
            feed = KillFeedOptions(parse_feed_region(args.feed_region), args.any_feed_mention,
                                   fallback_track, args.threshold,
                                   OCR_MODE_ARGS[args.feed_text_mode],
                                   parse_feed_divider(args.feed_divider) if args.feed_divider is not None else None,
                                   badge=badge, badge_feed_details=args.badge_feed_details,
                                   weapon_references=merge_weapon_references(
                                       load_weapon_references(args.settings or settings_path()),
                                       preset.get("weapon_references", ())))
            if args.only_weapon:
                labels = {reference.label.casefold() for reference in feed.weapon_references
                          if reference.mode == feed.mode}
                # Awards come from the KILL badge, not from a saved icon.
                missing = parse_weapon_filter(",".join(args.only_weapon)) - labels - BADGE_AWARDS
                if missing:
                    raise ValueError(f"No saved {feed.mode} weapon icon is labelled {', '.join(sorted(missing))}. "
                                     "Save one in Test feed OCR, or pass --settings.")
            results, montage = kill_montage(sources, args.player, before, after, args.output,
                                            audio_offset_ms=args.audio_offset_ms, workers=args.workers,
                                            feed=feed, acceleration=acceleration,
                                            output_format=args.montage_format or "mkv",
                                            mic_mix_track=args.mix_mic_track, style=style,
                                            weapons=parse_weapon_filter(",".join(args.only_weapon)))
            for result in results:
                if args.show_feed and result.badge_samples is not None:
                    print(f"{result.source.name}: KILL badge seen in {result.badge_samples} sample(s).")
                    print(f"  Readable score in {result.badge_score_samples} sample(s).")
                    if result.badge_feed_matches is not None:
                        print(f"  Linked to a kill-feed row: {result.badge_feed_matches} notification(s).")
                if args.show_feed and result.feed_scanned:
                    print(f"{result.source.name}: exact player name seen in {result.feed_mentions} sample(s), "
                          f"{result.feed_matches} matching current rule.")
                    print(f"  Left side: {result.feed_left_mentions}, right side: {result.feed_right_mentions}, "
                          f"side unknown: {result.feed_unknown_mentions} sample(s).")
                    if result.feed_green_mentions is not None:
                        print(f"  Player name marked green in {result.feed_green_mentions} sample(s).")
                    for spelling, count in result.feed_lookalikes.most_common():
                        print(f"  Green OCR look-alike {spelling}: {count} sample(s).")
                    for line, count in result.feed_rows.most_common(12):
                        print(f"  {count:>4}  {line}")
                    if result.feed_uncertain_rows:
                        print(f"  Skipped {result.feed_uncertain_rows} low-confidence or non-name OCR row(s).")
                    if not any(NAME_TOKEN.search(line) for line in result.feed_rows):
                        print("  No name-like text. Check --feed-region on footage with a visible kill feed.")
                for error in result.errors:
                    print(f"{result.source.name}: {error}", file=sys.stderr)
            print(f"Montage: {montage}" if montage else "No kill montage was created.")
            if any(result.errors for result in results):
                parser.exit(1)
            return
        score = args.score_pattern or (DEFAULT_SCORE if args.score else "")
        track = args.mic_track
        if track is None:
            track = 0 if args.player.strip() or score else "auto"
        options = (track, args.threshold, args.player, score, before, after)
        if is_folder:
            failed = 0
            candidates = 0
            exported = 0
            for result in process_batch(sources, options, args.output, audio_offset_ms=args.audio_offset_ms,
                                        acceleration=acceleration):
                candidates += len(result.clips)
                exported += len(result.exports)
                failed += bool(result.errors)
                for clip in result.clips:
                    print(f"{result.source.name}  {clip.start:.2f}–{clip.end:.2f}s  {', '.join(clip.reasons)}")
                for path in result.exports:
                    print(path)
                for error in result.errors:
                    print(f"{result.source.name}: {error}", file=sys.stderr)
            print(f"{len(sources)} recording(s), {candidates} candidate(s), "
                  f"{exported} exported, {failed} with errors.")
            if failed:
                parser.exit(1)
            return
        info = probe(args.recording)
        for index, track in enumerate(info.audio, 1):
            print(f"Audio track {index}: {track}")
        clips = scan(args.recording, info, *options, acceleration=acceleration)
        for clip in clips:
            print(f"{clip.start:.2f}–{clip.end:.2f}s  {', '.join(clip.reasons)}")
            if args.output is not None:
                print(cut_clip(args.recording, clip, args.output, audio_offset_ms=args.audio_offset_ms,
                               acceleration=acceleration)[0])
        print(f"{len(clips)} highlight candidate(s).")
    except (OSError, RuntimeError, ValueError, re.error) as error:
        parser.exit(1, f"QuickClip: {error}\n")


if __name__ == "__main__":
    main()
