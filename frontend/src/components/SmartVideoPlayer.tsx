// SPDX-License-Identifier: GPL-3.0-only
import { useMemo, useState, useEffect } from 'react';
import { MediaPlayer, MediaProvider, Poster, Track, useMediaRemote, useMediaState } from '@vidstack/react';
import { DefaultVideoLayout, defaultLayoutIcons } from '@vidstack/react/player/layouts/default';
import { RotateCcw, Video } from 'lucide-react';
import type { SubtitleTrackSource, TranscriptCue } from '../lib/mediaSubtitles';
import { useAuthenticatedMediaSource } from '../lib/useAuthenticatedMediaSource';
import { useI18n } from '../i18n';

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
  useEffect(() => {
    if (canPlay && !applied && time > 0) {
      remote.seek(time);
      setApplied(true);
    }
  }, [applied, canPlay, remote, time]);
  return null;
}

export function SmartVideoPlayer({ src, title, poster, cues = [], subtitleTracks = [], initialTime = 0, className = '' }: SmartVideoPlayerProps) {
  const { prefs } = useI18n();
  const mediaSource = useAuthenticatedMediaSource(src);
  const [brightness, setBrightness] = useState(100);
  const [contrast, setContrast] = useState(100);
  const [saturate, setSaturate] = useState(100);
  const hasExternalDefault = subtitleTracks.some((track) => track.default === true);
  const transcriptTrack = useMemo(() => cues.length ? ({
    cues: cues.map((cue) => ({ startTime: cue.start, endTime: cue.end, text: cue.text })),
  }) : null, [cues]);
  const filter = `brightness(${brightness}%) contrast(${contrast}%) saturate(${saturate}%)`;
  const playerStyle = { '--gs-video-filter': filter };
  return (
    <div className={`gs-smart-video ${className}`}>
      {mediaSource.url ? (
        <MediaPlayer key={mediaSource.attempt} className="gs-video-media" style={playerStyle} title={title} src={mediaSource.url} viewType="video" streamType="on-demand" playsInline preload="metadata">
          <MediaProvider>
            {poster && <Poster src={poster} alt={title} />}
            {transcriptTrack && <Track content={transcriptTrack} type="json" kind="subtitles" label="Русский · GraphSieve" lang="ru" default={!hasExternalDefault} />}
            {subtitleTracks.map((track) => (
              <Track key={track.src} src={track.src} type={track.format ?? 'vtt'} kind="subtitles" label={track.label} lang={track.language ?? 'ru'} default={track.default ?? false} />
            ))}
          </MediaProvider>
          <InitialSeek time={initialTime} />
          <DefaultVideoLayout
            icons={defaultLayoutIcons}
            colorScheme={prefs.theme}
            slots={{
              settingsMenuItemsEnd: (
                <div className="gs-video-effects-menu">
                  <div className="gs-player-section-title">Visual Effects</div>
                  <label>Яркость <output>{brightness}%</output><input type="range" min="40" max="160" value={brightness} onChange={(event) => setBrightness(Number(event.currentTarget.value))} /></label>
                  <label>Контраст <output>{contrast}%</output><input type="range" min="40" max="180" value={contrast} onChange={(event) => setContrast(Number(event.currentTarget.value))} /></label>
                  <label>Насыщенность <output>{saturate}%</output><input type="range" min="0" max="200" value={saturate} onChange={(event) => setSaturate(Number(event.currentTarget.value))} /></label>
                  <button type="button" className="gs-effects-reset" onClick={() => { setBrightness(100); setContrast(100); setSaturate(100); }}><RotateCcw size={13} /> Сбросить</button>
                </div>
              ),
            }}
          />
        </MediaPlayer>
      ) : (
        <div className="gs-media-source-state" role={mediaSource.error ? 'alert' : 'status'}>
          {mediaSource.error ? <><span>{mediaSource.error}</span><button type="button" onClick={mediaSource.retry}>Повторить загрузку</button></> : <><Video size={24} /><span>Загрузка видео{mediaSource.progress !== null && mediaSource.progress > 0 ? ` · ${mediaSource.progress}%` : '…'}</span></>}
        </div>
      )}
    </div>
  );
}
