// SPDX-License-Identifier: GPL-3.0-only

export interface TranscriptCue {
  start: number;
  end: number;
  text: string;
  speaker?: string;
}

export interface SubtitleTrackSource {
  src: string;
  label: string;
  language?: string;
  format?: 'vtt' | 'srt' | 'json';
  default?: boolean;
}

interface RawTranscriptSegment {
  start?: number | string;
  end?: number | string;
  start_seconds?: number | string;
  end_seconds?: number | string;
  startSeconds?: number | string;
  endSeconds?: number | string;
  text?: string;
  speaker?: string;
}

function toSeconds(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return Math.max(0, value);
  if (typeof value !== 'string' || !value.trim()) return null;
  const normalized = value.trim().replace(',', '.');
  if (/^\d+(?:\.\d+)?$/.test(normalized)) return Math.max(0, Number(normalized));
  const parts = normalized.split(':').map(Number);
  if (parts.length < 2 || parts.length > 3 || parts.some((part) => !Number.isFinite(part))) return null;
  const seconds = parts.pop() ?? 0;
  const minutes = parts.pop() ?? 0;
  const hours = parts.pop() ?? 0;
  return Math.max(0, hours * 3600 + minutes * 60 + seconds);
}

function normalizeSegment(segment: RawTranscriptSegment, duration: number): TranscriptCue | null {
  const start = toSeconds(segment.start_seconds ?? segment.startSeconds ?? segment.start);
  const end = toSeconds(segment.end_seconds ?? segment.endSeconds ?? segment.end);
  const text = typeof segment.text === 'string' ? segment.text.trim() : '';
  if (start === null || !text) return null;
  const safeEnd = end !== null && end > start ? end : Math.min(duration || start + 5, start + 5);
  return { start, end: Math.max(start + 0.05, safeEnd), text, ...(segment.speaker ? { speaker: segment.speaker } : {}) };
}

/** Maps the legacy transcript string and structured faster-whisper segments to player cues. */
export function mapGraphSieveTranscript(value: unknown, mediaDuration = 0): TranscriptCue[] {
  const duration = Number.isFinite(mediaDuration) && mediaDuration > 0 ? mediaDuration : 0;
  if (Array.isArray(value)) {
    const items: unknown[] = value;
    return items
      .map((item: unknown) => item && typeof item === 'object' ? normalizeSegment(item as RawTranscriptSegment, duration) : null)
      .filter((cue): cue is TranscriptCue => cue !== null)
      .sort((a, b) => a.start - b.start);
  }
  if (typeof value !== 'string' || !value.trim()) return [];
  let source = value.replace(/^\s*\[language\s*:\s*[^\]]+\]\s*/i, '').trim();

  try {
    const parsed: unknown = JSON.parse(source);
    if (Array.isArray(parsed)) return mapGraphSieveTranscript(parsed, duration);
    if (parsed && typeof parsed === 'object' && 'segments' in parsed) {
      const segments = (parsed as { segments?: unknown }).segments;
      if (Array.isArray(segments)) return mapGraphSieveTranscript(segments, duration);
    }
  } catch {
    // The persisted GraphSieve format is commonly a timestamped plain-text string.
  }

  const cues: TranscriptCue[] = [];
  const srtVttPattern = /(\d{1,2}:\d{2}:\d{2}[,.]\d{3}|\d{1,2}:\d{2}[,.]\d{3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}[,.]\d{3}|\d{1,2}:\d{2}[,.]\d{3})\s*\n([\s\S]*?)(?=\n\s*\n|$)/g;
  for (const match of source.matchAll(srtVttPattern)) {
    const start = toSeconds(match[1]);
    const end = toSeconds(match[2]);
    const text = match[3].replace(/<[^>]+>/g, '').trim();
    if (start !== null && end !== null && end > start && text) cues.push({ start, end, text });
  }
  if (cues.length) return cues;

  const rangePattern = /(?<![\w.])(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?):\s*(?:\[([^\]]+)\]\s*)?/g;
  const ranges = Array.from(source.matchAll(rangePattern));
  if (ranges.length) {
    return ranges.flatMap((match, index) => {
      const start = Number(match[1]);
      const end = Number(match[2]);
      const textStart = (match.index ?? 0) + match[0].length;
      const textEnd = index + 1 < ranges.length ? (ranges[index + 1].index ?? source.length) : source.length;
      const text = source.slice(textStart, textEnd).split(/\r?\n/, 1)[0].trim();
      return Number.isFinite(start) && Number.isFinite(end) && end > start && text
        ? [{ start, end, text, ...(match[3] ? { speaker: match[3] } : {}) }]
        : [];
    });
  }

  const timestampPattern = /(\d{1,2}:\d{2}(?::\d{2})?(?:[,.]\d{1,3})?)(?=\s*[^\d\s])\s*/g;
  const timestamps = Array.from(source.matchAll(timestampPattern));
  if (timestamps.length) {
    return timestamps.flatMap((match, index) => {
      const start = toSeconds(match[1]);
      const textStart = (match.index ?? 0) + match[0].length;
      const textEnd = index + 1 < timestamps.length ? (timestamps[index + 1].index ?? source.length) : source.length;
      const text = source.slice(textStart, textEnd).split(/\r?\n/, 1)[0].trim();
      const next = index + 1 < timestamps.length ? toSeconds(timestamps[index + 1][1]) : null;
      const end = next !== null && next > (start ?? 0) ? next : Math.min(duration || (start ?? 0) + 5, (start ?? 0) + 5);
      return start !== null && text ? [{ start, end: Math.max(start + 0.05, end), text }] : [];
    });
  }

  return [];
}

export function transcriptCuesToVtt(cues: TranscriptCue[]): string {
  const timestamp = (seconds: number): string => {
    const safe = Math.max(0, seconds);
    const hours = Math.floor(safe / 3600);
    const minutes = Math.floor((safe % 3600) / 60);
    const wholeSeconds = Math.floor(safe % 60);
    const milliseconds = Math.floor((safe - Math.floor(safe)) * 1000);
    return [String(hours).padStart(2, '0'), String(minutes).padStart(2, '0'), String(wholeSeconds).padStart(2, '0')].join(':') + '.' + String(milliseconds).padStart(3, '0');
  };
  return 'WEBVTT\n\n' + cues.map((cue) => `${timestamp(cue.start)} --> ${timestamp(cue.end)}\n${cue.text.replace(/\s+/g, ' ')}`).join('\n\n');
}
