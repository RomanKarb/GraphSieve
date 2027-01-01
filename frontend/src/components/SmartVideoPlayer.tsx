// SPDX-License-Identifier: GPL-3.0-only
import { useMemo, useState, useEffect, type CSSProperties } from 'react';
import { MediaPlayer, MediaProvider, Poster, Track, useMediaRemote, useMediaState } from '@vidstack/react';
import { DefaultVideoLayout, defaultLayoutIcons } from '@vidstack/react/player/layouts/default';
import { RotateCcw, SlidersHorizontal } from 'lucide-react';
import type { SubtitleTrackSource, TranscriptCue } from '../../lib/mediaSubtitles';

interface SmartVideoPlayerProps {
  src: string;
  title: string;
  poster?: string;
  duration?: number;
  cues?: TranscriptCue[];
  subtitleTracks?: SubtitleTrackSource[];
  initialTime?: number;
  className?: string;
}

function InitialSeek({ time }: { time: number }) {
  const canPlay = useMediaState('canPlay');
  const remote = useMediaRemote();
  const [applied, setApplied] = useState(false);
  useEffect(() => { if (canPlay && !applied && time > 0) { remote.seek(time); setApplied(true); } }, [applied, canPlay, remote, time]);
  return null;
}

export function SmartVideoPlayer({ src, title, poster, cues = [], subtitleTracks = [], initialTime = 0, className = '' }: SmartVideoPlayerProps) {
  const [brightness, setBrightness] = useState(100);
  const [contrast, setContrast] = useState(100);
  const [saturate, setSaturate] = useState(100);
  const [effectsOpen, setEffectsOpen] = useState(false);
  const transcriptTrack = useMemo(() => cues.length ? ({
    cues: cues.map((cue) => ({ startTime: cue.start, endTime: cue.end, text: cue.text })),
  }) : null, [cues]);
  const filter = `brightness(${brightness}%) contrast(${contrast}%) saturate(${saturate}%)`;
  const playerStyle = { '--gs-video-filter': filter } as CSSProperties;
  return (
    <div className={`gs-smart-video ${className}`}>
      <MediaPlayer className="gs-video-media" style={playerStyle} title={title} src={src} viewType="video" streamType="on-demand" playsInline>
        <MediaProvider>
          {poster && <Poster src={poster} alt={title} />}
          {transcriptTrack && <Track content={transcriptTrack} type="json" kind="subtitles" label="Русский · GraphSieve" lang="ru" default />}
          {subtitleTracks.map((track) => (
            <Track key={track.src} src={track.src} type={track.format ?? 'vtt'} kind="subtitles" label={track.label} lang={track.language ?? 'ru'} default={track.default ?? false} />
          ))}
        </MediaProvider>
        <InitialSeek time={initialTime} />
        <DefaultVideoLayout icons={defaultLayoutIcons} colorScheme="dark" />
      </MediaPlayer>
      <div className="gs-video-effects">
        <button type="button" className={effectsOpen ? 'active' : ''} onClick={() => setEffectsOpen((open) => !open)} aria-expanded={effectsOpen}>
          <SlidersHorizontal size={15} /> Visual Effects
        </button>
        {effectsOpen && (
          <div className="gs-video-effects-panel">
            <label>Яркость <output>{brightness}%</output><input type="range" min="40" max="160" value={brightness} onChange={(event) => setBrightness(Number(event.currentTarget.value))} /></label>
            <label>Контраст <output>{contrast}%</output><input type="range" min="40" max="180" value={contrast} onChange={(event) => setContrast(Number(event.currentTarget.value))} /></label>
            <label>Насыщенность <output>{saturate}%</output><input type="range" min="0" max="200" value={saturate} onChange={(event) => setSaturate(Number(event.currentTarget.value))} /></label>
            <button type="button" className="gs-effects-reset" onClick={() => { setBrightness(100); setContrast(100); setSaturate(100); }}><RotateCcw size={13} /> Сбросить</button>
          </div>
        )}
      </div>
    </div>
  );
}
