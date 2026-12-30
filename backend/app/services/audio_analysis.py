# SPDX-License-Identifier: GPL-3.0-only
"""Bounded-memory audio metadata and acoustic feature extraction.

Only a short middle sample is decoded. Mutagen is used for tags; soundfile is
preferred for sampling and FFmpeg is the portable fallback.
"""
from __future__ import annotations

import base64
import math
import subprocess
from pathlib import Path
from typing import Any

NOTE_NAMES = ('C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B')
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

def _first_tag(tags: Any, keys: tuple[str, ...]) -> str:
    if not tags:
        return ''
    lowered = {str(key).casefold(): value for key, value in tags.items()}
    for key in keys:
        value = lowered.get(key.casefold())
        if value is None:
            continue
        if hasattr(value, 'text'):
            value = value.text
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ''
        if hasattr(value, 'value') and not isinstance(value, (str, bytes)):
            value = value.value
        if isinstance(value, bytes):
            try:
                value = value.decode('utf-8', errors='replace')
            except Exception:
                continue
        text = str(value).strip()
        if text:
            return text[:500]
    return ''

def _cover_art(audio: Any) -> bytes | None:
    tags = getattr(audio, 'tags', None)
    if tags:
        for key, value in tags.items():
            if str(key).upper().startswith('APIC'):
                data = getattr(value, 'data', None)
                if data:
                    return bytes(data)
        for key in ('covr', 'metadata_block_picture'):
            value = tags.get(key)
            if value:
                try:
                    value = value[0] if isinstance(value, (list, tuple)) else value
                    if key == 'metadata_block_picture':
                        from mutagen.flac import Picture
                        raw = base64.b64decode(value)
                        value = Picture(raw)
                    data = getattr(value, 'data', value)
                    if isinstance(data, bytes):
                        return data
                except Exception:
                    pass
    for picture in getattr(audio, 'pictures', []) or []:
        data = getattr(picture, 'data', None)
        if data:
            return bytes(data)
    return None

def extract_audio_metadata(path: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        'title': Path(path).stem, 'artist': '', 'album': '', 'genre': '', 'year': '',
        'duration': 0.0, 'bitrate': 0, 'sample_rate': 0, 'channels': 0,
        'cover_art': None,
    }
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path, easy=False)
        if audio is not None:
            info = getattr(audio, 'info', None)
            if info:
                result['duration'] = float(getattr(info, 'length', 0) or 0)
                result['bitrate'] = int(getattr(info, 'bitrate', 0) or 0)
                result['sample_rate'] = int(getattr(info, 'sample_rate', 0) or 0)
                result['channels'] = int(getattr(info, 'channels', 0) or 0)
            tags = getattr(audio, 'tags', None)
            result['title'] = _first_tag(tags, ('title', 'TIT2', '\xa9nam')) or result['title']
            result['artist'] = _first_tag(tags, ('artist', 'albumartist', 'TPE1', 'TPE2', '\xa9ART'))
            result['album'] = _first_tag(tags, ('album', 'TALB', '\xa9alb'))
            result['genre'] = _first_tag(tags, ('genre', 'TCON', '\xa9gen'))
            result['year'] = _first_tag(tags, ('date', 'year', 'TDRC', 'TYER', '\xa9day'))[:4]
            result['cover_art'] = _cover_art(audio)
    except Exception:
        pass
    if not result['duration']:
        try:
            from app.services.modules import module_registry
            probe = subprocess.run([
                module_registry.binary_path('ffprobe', 'ffprobe'), '-v', 'error',
                '-show_entries', 'format=duration,bit_rate:stream=sample_rate,channels',
                '-of', 'json', path,
            ], capture_output=True, text=True, timeout=20)
            data = __import__('json').loads(probe.stdout or '{}') if probe.returncode == 0 else {}
            result['duration'] = float((data.get('format') or {}).get('duration') or 0)
            result['bitrate'] = int((data.get('format') or {}).get('bit_rate') or result['bitrate'] or 0)
            for stream in data.get('streams') or []:
                if stream.get('sample_rate'):
                    result['sample_rate'] = int(stream['sample_rate'])
                    result['channels'] = int(stream.get('channels') or 0)
                    break
        except Exception:
            pass
    return result

def _read_middle_sample(path: str, duration: float, seconds: int = 30, sample_rate: int = 22050):
    import numpy as np
    # soundfile seeks to the middle and decodes only the requested window.
    try:
        import soundfile as sf
        with sf.SoundFile(path) as source:
            rate = int(source.samplerate)
            frames = min(len(source), int(seconds * rate))
            start = max(0, (len(source) - frames) // 2)
            source.seek(start)
            audio = source.read(frames, dtype='float32', always_2d=True)
            samples = audio.mean(axis=1) if audio.size else np.zeros(0, dtype=np.float32)
            if rate != sample_rate and len(samples):
                target_length = max(1, int(len(samples) * sample_rate / rate))
                samples = np.interp(np.linspace(0, len(samples)-1, target_length),
                                    np.arange(len(samples)), samples).astype(np.float32)
            return samples, sample_rate
    except Exception:
        pass
    # FFmpeg decodes a bounded 30-second middle excerpt to mono PCM, never the full file.
    from app.services.modules import module_registry
    offset = max(0.0, (float(duration or 0) - seconds) / 2.0)
    command = [
        module_registry.binary_path('ffmpeg', 'ffmpeg'), '-hide_banner', '-loglevel', 'error',
        '-ss', str(offset), '-i', path, '-t', str(seconds), '-vn', '-ac', '1',
        '-ar', str(sample_rate), '-f', 'f32le', 'pipe:1',
    ]
    completed = subprocess.run(command, capture_output=True, timeout=90, check=False)
    if completed.returncode != 0 or not completed.stdout:
        raise RuntimeError((completed.stderr or b'FFmpeg could not decode a short audio sample').decode('utf-8', errors='replace')[-1000:])
    return np.frombuffer(completed.stdout, dtype='<f4').copy(), sample_rate

def _estimate_bpm(samples, sample_rate: int) -> float | None:
    import numpy as np
    hop = 512
    if len(samples) < sample_rate * 4:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(samples, 2048)[::hop]
    envelope = np.sqrt(np.mean(frames * frames, axis=1))
    onset = np.maximum(0.0, np.diff(envelope, prepend=envelope[0]))
    onset -= onset.mean()
    if float(np.linalg.norm(onset)) < 1e-5:
        return None
    corr = np.correlate(onset, onset, mode='full')[len(onset)-1:]
    min_lag = max(1, int(60 * sample_rate / (hop * 180)))
    max_lag = min(len(corr)-1, int(60 * sample_rate / (hop * 55)))
    if max_lag <= min_lag:
        return None
    lag = min_lag + int(np.argmax(corr[min_lag:max_lag+1]))
    bpm = 60.0 * sample_rate / (hop * lag)
    if bpm < 55 or bpm > 180:
        return None
    return round(float(bpm), 1)

def _estimate_key(samples, sample_rate: int) -> tuple[str, str] | tuple[None, None]:
    import numpy as np
    if len(samples) < sample_rate * 3:
        return None, None
    frame_size = 8192
    hop = 4096
    window = np.hanning(frame_size).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(samples, frame_size)[::hop]
    spectra = np.abs(np.fft.rfft(frames * window, axis=1))
    freqs = np.fft.rfftfreq(frame_size, 1.0 / sample_rate)
    valid = freqs > 25
    midi = np.rint(69 + 12 * np.log2(np.maximum(freqs[valid], 1e-6) / 440.0)).astype(int)
    pitch_classes = midi % 12
    chroma = np.zeros(12, dtype=np.float64)
    for index, pitch in enumerate(pitch_classes):
        chroma[pitch] += float(spectra[:, valid][:, index].sum())
    if not np.any(chroma):
        return None, None
    chroma /= np.linalg.norm(chroma) or 1.0
    best = (-1.0, None, None)
    for root in range(12):
        for scale, profile in (('major', MAJOR_PROFILE), ('minor', MINOR_PROFILE)):
            shifted = np.roll(np.asarray(profile, dtype=np.float64), root)
            shifted /= np.linalg.norm(shifted)
            score = float(np.dot(chroma, shifted))
            if score > best[0]:
                best = (score, NOTE_NAMES[root], scale)
    return best[1], best[2]

def _voice_activity(samples, sample_rate: int) -> tuple[bool, float]:
    import numpy as np
    if not len(samples):
        return False, 0.0
    try:
        import webrtcvad
        vad = webrtcvad.Vad(2)
        target_rate = 16000
        converted = np.interp(
            np.linspace(0, len(samples)-1, max(1, int(len(samples)*target_rate/sample_rate))),
            np.arange(len(samples)), samples,
        )
        pcm = np.clip(converted * 32767, -32768, 32767).astype('<i2').tobytes()
        frame_bytes = int(target_rate * 30 / 1000) * 2
        frames = [pcm[i:i+frame_bytes] for i in range(0, len(pcm)-frame_bytes+1, frame_bytes)]
        voiced = sum(1 for frame in frames if vad.is_speech(frame, target_rate))
        ratio = voiced / max(1, len(frames))
        return ratio >= 0.025, float(ratio)
    except Exception:
        # Conservative fallback: speech-like spectral centroid and zero-crossing
        # variation over 30 ms windows. This is a gate, not a speech transcript.
        frame = max(1, int(sample_rate * .03))
        chunks = [samples[i:i+frame] for i in range(0, len(samples)-frame+1, frame)]
        active = []
        for chunk in chunks:
            rms = float(np.sqrt(np.mean(chunk * chunk)))
            if rms < 0.008:
                continue
            zcr = float(np.mean(np.abs(np.diff(np.signbit(chunk)))))
            active.append(1.0 if 0.015 < zcr < 0.28 else 0.0)
        ratio = sum(active) / max(1, len(active))
        return ratio >= 0.24, ratio

def analyze_audio(path: str, sample_seconds: int = 30) -> dict[str, Any]:
    import numpy as np
    result = extract_audio_metadata(path)
    sample, rate = _read_middle_sample(path, result.get('duration', 0), seconds=sample_seconds)
    if len(sample):
        rms = float(np.sqrt(np.mean(sample * sample)))
        frame_size = 2048
        frames = np.lib.stride_tricks.sliding_window_view(sample, frame_size)[::1024] if len(sample) >= frame_size else sample.reshape(1, -1)
        if frames.shape[1] > 1:
            centroid = np.fft.rfftfreq(frames.shape[1], 1.0 / rate)
            magnitudes = np.abs(np.fft.rfft(frames * np.hanning(frames.shape[1]), axis=1))
            spectral_centroid = float(np.mean((magnitudes * centroid).sum(axis=1) / (magnitudes.sum(axis=1) + 1e-9)))
        else:
            spectral_centroid = 0.0
        bpm = _estimate_bpm(sample, rate)
        key, scale = _estimate_key(sample, rate)
        has_voice, voice_ratio = _voice_activity(sample, rate)
    else:
        rms = spectral_centroid = voice_ratio = 0.0
        bpm = key = scale = None
        has_voice = False
    tagged_music = bool(result.get('artist') or result.get('album') or result.get('genre'))
    if has_voice and not tagged_music:
        kind = 'speech'
    elif float(result.get('duration') or 0) <= 12 and not tagged_music and (rms < 0.025 or not bpm):
        kind = 'sound_effect'
    elif tagged_music and has_voice:
        kind = 'music_with_vocals'
    elif tagged_music or bpm:
        kind = 'instrumental'
    else:
        kind = 'audio'
    result.update({
        'bpm': bpm, 'key': key, 'scale': scale, 'rms': round(rms, 6),
        'spectral_centroid': round(spectral_centroid, 2),
        'has_voice': bool(has_voice), 'voice_activity_ratio': round(float(voice_ratio), 4),
        'audio_kind': kind, 'sample_seconds': int(sample_seconds),
    })
    return result
