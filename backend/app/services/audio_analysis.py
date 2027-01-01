# SPDX-License-Identifier: GPL-3.0-only
"""Fast, bounded audio metadata and acoustic analysis for GraphSieve."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

AUDIO_EXT = {".mp3", ".wav", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wma", ".aiff"}

def whisper_vad_filter_for_path(path: str) -> bool:
    """Never use VAD as a gate for music files: quiet vocals can be discarded."""
    return Path(path).suffix.lower() not in AUDIO_EXT



def _first(value):
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


def _metadata_tag_value(value, depth=0):
    """Convert Mutagen/ID3/MP4 tag values to bounded JSON-safe text."""
    if depth >= 3:
        return str(value)[:500]
    if value is None or isinstance(value, (str, bool, int, float)):
        return str(value)[:1200] if not isinstance(value, (bool, int, float)) else value
    if isinstance(value, bytes):
        return value[:1200].decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_metadata_tag_value(item, depth + 1) for item in list(value)[:20]]
    if isinstance(value, dict):
        return {
            str(key)[:100]: _metadata_tag_value(item, depth + 1)
            for key, item in list(value.items())[:50]
        }
    for attribute in ("text", "value", "data"):
        try:
            item = getattr(value, attribute, None)
            if item is not None and item is not value:
                return _metadata_tag_value(item, depth + 1)
        except Exception:
            pass
    return str(value)[:500]


def _cover_bytes(audio_file):
    tags = getattr(audio_file, "tags", None)
    if not tags:
        return None
    try:
        pictures = tags.getall("APIC")
        if pictures:
            return bytes(pictures[0].data)
    except Exception:
        pass
    try:
        pictures = getattr(audio_file, "pictures", None)
        if pictures:
            return bytes(pictures[0].data)
    except Exception:
        pass
    for key in ("covr", "metadata_block_picture"):
        try:
            value = tags.get(key)
            if value:
                item = value[0] if isinstance(value, (list, tuple)) else value
                data = getattr(item, "data", item)
                if isinstance(data, bytes):
                    return data
        except Exception:
            pass
    return None


def _write_generated_cover(media_id: int, title: str, artist: str, duration: float) -> str:
    """Create a deterministic waveform-style fallback cover when no art is embedded."""
    from PIL import Image, ImageDraw
    from app.core.config import settings, resolve_data_path

    size = 360
    image = Image.new("RGB", (size, size), (18, 22, 32))
    draw = ImageDraw.Draw(image)
    center = size // 2
    for x in range(18, size - 18, 5):
        phase = (x - 18) / max(1, size - 36)
        envelope = 18 + int(74 * abs(math.sin(phase * math.pi * 5)))
        draw.line((x, center - envelope, x, center + envelope), fill=(78, 151, 196), width=2)
    draw.ellipse((center - 54, center - 54, center + 54, center + 54), outline=(115, 190, 219), width=3)
    draw.ellipse((center - 9, center - 9, center + 9, center + 9), fill=(115, 190, 219))
    # The default PIL font is not Unicode-complete on every platform; avoid
    # failing a first-run preview on Cyrillic or other non-Latin ID3 tags.
    draw.text((18, size - 49), "AUDIO", fill=(230, 235, 242))
    draw.text((18, size - 29), f"{int(max(0, duration) // 60):02d}:{int(max(0, duration) % 60):02d}", fill=(155, 169, 186))
    target = resolve_data_path(settings.data_dir) / "thumbnails" / f"{media_id}.webp"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        image.save(target, "WEBP", quality=72, method=4)
        return target.name
    except Exception:
        target = target.with_suffix(".jpg")
        image.save(target, "JPEG", quality=72, optimize=True, progressive=True)
        return target.name


def extract_audio_metadata(path: str, media_id: int | None = None) -> dict:
    """Read tags/duration quickly; decode no audio samples at this stage."""
    result = {
        "duration": 0.0, "bitrate": 0, "sample_rate": 0, "channels": 0,
        "title": "", "artist": "", "album": "", "genre": "", "year": "",
        "thumbnail": "", "source_metadata": {},
    }
    audio = None
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path, easy=False)
        if audio is not None:
            info = getattr(audio, "info", None)
            result["duration"] = float(getattr(info, "length", 0) or 0)
            result["bitrate"] = int(getattr(info, "bitrate", 0) or 0)
            result["sample_rate"] = int(getattr(info, "sample_rate", 0) or 0)
            result["channels"] = int(getattr(info, "channels", 0) or 0)
            raw_tags = getattr(audio, "tags", None) or {}
            try:
                raw_items = list(raw_tags.items())[:100]
            except Exception:
                raw_items = []
            result["source_metadata"] = {
                "mutagen": {
                    "container": type(audio).__name__,
                    "info": {
                        "length": result["duration"],
                        "bitrate": result["bitrate"],
                        "sample_rate": result["sample_rate"],
                        "channels": result["channels"],
                    },
                    "tags": {
                        str(key)[:100]: _metadata_tag_value(value)
                        for key, value in raw_items
                    },
                }
            }
            easy = MutagenFile(path, easy=True)
            tags = getattr(easy, "tags", None) or {}
            for field, candidates in {
                "title": ("title", "TIT2", "\xa9nam"),
                "artist": ("artist", "TPE1", "\xa9ART"),
                "album": ("album", "TALB", "\xa9alb"),
                "genre": ("genre", "TCON"),
                "year": ("date", "year", "TDRC", "TYER"),
            }.items():
                value = ""
                for key in candidates:
                    try:
                        value = _first(tags.get(key))
                    except Exception:
                        value = ""
                    if value:
                        break
                result[field] = value[:512]
            result["thumbnail_bytes"] = _cover_bytes(audio)
    except Exception:
        # Mutagen is intentionally optional at runtime. ffprobe still provides
        # codec-independent duration/bitrate/sample-rate metadata when available.
        pass

    if not result["duration"] or not result["sample_rate"]:
        try:
            from app.services.modules import module_registry
            ffprobe = module_registry.binary_path("ffprobe", "ffprobe")
            completed = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries",
                 "format=duration,bit_rate:format_tags=title,artist,album,genre,date:"
                 "stream=sample_rate,channels,bit_rate:stream_tags=title,artist,album,genre",
                 "-of", "json", str(path)],
                capture_output=True, text=True, timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode == 0:
                data = json.loads(completed.stdout or "{}")
                if not isinstance(data, dict):
                    data = {}
                fmt = data.get("format") or {}
                streams = data.get("streams") or []
                if not isinstance(fmt, dict):
                    fmt = {}
                if not isinstance(streams, list):
                    streams = []
                result["source_metadata"]["ffprobe"] = {
                    "format": {
                        "duration": _metadata_tag_value(fmt.get("duration")),
                        "bit_rate": _metadata_tag_value(fmt.get("bit_rate")),
                        "tags": _metadata_tag_value(fmt.get("tags") or {}),
                    },
                    "streams": [
                        {
                            "codec_type": _metadata_tag_value(stream.get("codec_type")),
                            "codec_name": _metadata_tag_value(stream.get("codec_name")),
                            "sample_rate": _metadata_tag_value(stream.get("sample_rate")),
                            "channels": _metadata_tag_value(stream.get("channels")),
                            "bit_rate": _metadata_tag_value(stream.get("bit_rate")),
                            "tags": _metadata_tag_value(stream.get("tags") or {}),
                        }
                        for stream in streams[:16] if isinstance(stream, dict)
                    ],
                }
                result["duration"] = result["duration"] or float(fmt.get("duration") or 0)
                result["bitrate"] = result["bitrate"] or int(fmt.get("bit_rate") or 0)
                tags = fmt.get("tags") or {}
                for field in ("title", "artist", "album", "genre", "year"):
                    if not result[field]:
                        result[field] = str(tags.get(field) or tags.get("date") or "")[:512]
                for stream in data.get("streams") or []:
                    if stream.get("sample_rate"):
                        result["sample_rate"] = result["sample_rate"] or int(stream["sample_rate"])
                        result["channels"] = result["channels"] or int(stream.get("channels") or 0)
                        break
        except Exception:
            pass

    if media_id is not None:
        cover = result.pop("thumbnail_bytes", None)
        try:
            if cover:
                from app.services.media_preview import save_cover_thumbnail
                result["thumbnail"] = save_cover_thumbnail(cover, media_id)
            else:
                result["thumbnail"] = _write_generated_cover(
                    media_id, result["title"], result["artist"], result["duration"]
                )
        except Exception:
            result["thumbnail"] = ""
    else:
        result.pop("thumbnail_bytes", None)
    return result


def _decode_sample(path: str, duration: float):
    """Decode only a central 30-second mono window; never load the complete track."""
    start = max(0.0, float(duration or 0) / 2.0 - 15.0)
    try:
        from app.services.modules import module_registry
        ffmpeg = module_registry.binary_path("ffmpeg", "ffmpeg")
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}",
             "-i", str(path), "-t", "30", "-vn", "-ac", "1", "-ar", "16000",
             "-f", "s16le", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and result.stdout:
            # 30 s * 16 kHz * 2 bytes; guard malformed/malicious decoder output.
            return result.stdout[:960000]
    except Exception:
        pass
    try:
        import soundfile as sf
        info = sf.info(str(path))
        rate = int(info.samplerate)
        offset = max(0, int((float(info.duration) / 2.0 - 15.0) * rate))
        frames = sf.read(str(path), start=offset, frames=30 * rate, dtype="int16", always_2d=True)[0]
        if frames.size:
            mono = frames.mean(axis=1).astype("<i2")
            if rate != 16000:
                # Small-window linear resampling fallback (no full-file allocation).
                import numpy as np
                target_len = min(480000, max(1, int(len(mono) * 16000 / rate)))
                positions = np.linspace(0, len(mono) - 1, target_len)
                mono = np.interp(positions, np.arange(len(mono)), mono).astype("<i2")
            return mono.tobytes()[:960000]
    except Exception:
        pass
    return b""


def _vad_detect(pcm: bytes, sample_rate: int = 16000) -> tuple[bool, float]:
    try:
        import webrtcvad
        vad = webrtcvad.Vad(2)
        frame_bytes = int(sample_rate * 0.03) * 2
        total = voiced = 0
        for offset in range(0, len(pcm) - frame_bytes + 1, frame_bytes):
            total += 1
            if vad.is_speech(pcm[offset:offset + frame_bytes], sample_rate):
                voiced += 1
        ratio = voiced / total if total else 0.0
        return ratio >= 0.12, ratio
    except Exception:
        return False, 0.0


def analyze_audio(path: str, duration: float = 0.0) -> dict:
    """Calculate inexpensive features over one bounded 30-second window."""
    empty = {
        "bpm": None, "key": "", "scale": "", "rms": 0.0, "energy": 0.0,
        "spectral_centroid": 0.0, "voice_present": False, "vad_ratio": 0.0,
        "audio_type": "звуковой эффект", "mood": "не определено", "tags": [],
        "sample_seconds": 0,
    }
    pcm = _decode_sample(path, duration)
    if not pcm:
        return empty
    try:
        import numpy as np
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size < 2048:
            return empty
        rms = float(np.sqrt(np.mean(samples * samples)))
        frame_size, hop = 1024, 512
        if samples.size < frame_size:
            return empty
        frames = np.lib.stride_tricks.sliding_window_view(samples, frame_size)[::hop]
        window = np.hanning(frame_size).astype(np.float32)
        spectra = np.abs(np.fft.rfft(frames * window, axis=1))
        frequencies = np.fft.rfftfreq(frame_size, 1.0 / 16000.0)
        magnitudes = spectra + 1e-8
        centroid = float(np.mean((magnitudes * frequencies).sum(axis=1) / magnitudes.sum(axis=1)))
        energy_frames = np.sqrt(np.mean(frames * frames, axis=1))
        flux = np.maximum(0.0, np.diff(magnitudes, axis=0)).sum(axis=1)
        bpm = None
        if flux.size > 12 and float(flux.std()) > 1e-8:
            envelope = flux - flux.mean()
            correlation = np.correlate(envelope, envelope, mode="full")[len(envelope) - 1:]
            fps = 16000.0 / hop
            low_lag = max(1, int(fps * 60 / 180))
            high_lag = min(len(correlation) - 1, int(fps * 60 / 60))
            if high_lag > low_lag:
                lag = low_lag + int(np.argmax(correlation[low_lag:high_lag + 1]))
                bpm_value = 60.0 * fps / lag
                bpm = round(float(bpm_value), 1) if 55 <= bpm_value <= 190 else None

        # Chroma-like pitch-class vote from spectral peaks; deliberately treated
        # as an estimate rather than ground truth for noisy/live recordings.
        chroma = np.zeros(12, dtype=np.float64)
        for column, hz in enumerate(frequencies):
            if 45 <= hz <= 3500:
                midi = int(round(69 + 12 * math.log2(hz / 440.0)))
                chroma[midi % 12] += float(magnitudes[:, column].sum())
        note_names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
        major = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
        minor = np.array([6.33, 2.68, 3.52, 5.38, 2.6, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
        key, scale = "", ""
        if float(chroma.sum()) > 1e-8:
            normalized = (chroma - chroma.mean()) / (chroma.std() + 1e-8)
            scores = []
            for root in range(12):
                for label, profile in (("major", major), ("minor", minor)):
                    scores.append((float(np.dot(normalized, np.roll(profile, root))), root, label))
            _, root, scale = max(scores)
            key = note_names[root]

        vad_present, vad_ratio = _vad_detect(pcm)
        speech_band_ratio = 0.0
        if spectra.size:
            band = (frequencies >= 250) & (frequencies <= 3800)
            speech_band_ratio = float(magnitudes[:, band].sum() / magnitudes.sum())
        voice_present = bool(vad_present or (speech_band_ratio > 0.48 and 0.006 < rms < 0.25 and centroid < 4200))
        energy = min(1.0, max(0.0, rms * 2.2))
        music_like = bool(bpm is not None or (key and centroid > 250 and rms > 0.008))
        if voice_present and music_like:
            audio_type = "музыкальный трек"
        elif voice_present:
            audio_type = "голосовая запись / речь"
        elif music_like:
            audio_type = "инструментал / бит"
        elif float(duration or 0) <= 30:
            audio_type = "звуковой эффект"
        else:
            audio_type = "голосовая запись / речь"

        mood_tags = []
        if energy >= 0.62 and (bpm or 0) >= 118:
            mood_tags.extend(("энергичный", "ночной драйв"))
        elif energy <= 0.32:
            mood_tags.extend(("спокойный", "чилл", "фон для работы"))
        elif bpm and bpm >= 120:
            mood_tags.append("бодрый")
        else:
            mood_tags.append("умеренная энергия")
        mood_tags.append("яркое звучание" if centroid >= 2600 else "мягкое звучание")
        return {
            "bpm": bpm, "key": key, "scale": scale,
            "rms": round(rms, 6), "energy": round(energy, 4),
            "spectral_centroid": round(centroid, 2),
            "voice_present": voice_present, "vad_ratio": round(vad_ratio, 4),
            "audio_type": audio_type, "mood": ", ".join(mood_tags[:3]),
            "tags": mood_tags[:8], "sample_seconds": min(30, int(samples.size / 16000)),
        }
    except Exception:
        return empty
