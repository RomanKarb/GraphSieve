// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useMemo, useRef, useState, type CSSProperties, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { MediaPlayer, MediaProvider, useMediaRemote, useMediaState } from '@vidstack/react';
import { DefaultAudioLayout, defaultLayoutIcons } from '@vidstack/react/player/layouts/default';
import { AudioLines, Captions, Music2, Sparkles } from 'lucide-react';
import type { TranscriptCue } from '../lib/mediaSubtitles';
import { useAuthenticatedMediaSource } from '../lib/useAuthenticatedMediaSource';
import { useI18n } from '../i18n';

interface SmartAudioPlayerProps {
  src: string;
  title: string;
  artist?: string;
  album?: string;
  cover?: string;
  metadata?: string[];
  cues?: TranscriptCue[];
  className?: string;
}

interface AudioGraph {
  context: AudioContext;
  source: MediaElementAudioSourceNode;
  element: HTMLMediaElement;
  highPass: BiquadFilterNode;
  voice: BiquadFilterNode;
  bass: BiquadFilterNode;
  compressor: DynamicsCompressorNode;
  gain: GainNode;
}

const audioGraphs = new WeakMap<HTMLMediaElement, AudioGraph>();

function formatTime(seconds: number): string {
  const value = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
  return Math.floor(value / 60) + ':' + String(value % 60).padStart(2, '0');
}

function TranscriptPanel({ cues, visible, host }: { cues: TranscriptCue[]; visible: boolean; host: HTMLDivElement }) {
  const currentTime = useMediaState('currentTime');
  const remote = useMediaRemote();
  const [ended, setEnded] = useState(false);
  const firstCue = cues[0];
  const lastCue = cues[cues.length - 1];
  const activeIndex = useMemo(() => {
    const current = cues.findIndex((cue) => currentTime >= cue.start && currentTime < cue.end);
    if (current >= 0) return current;
    // Keep the final phrase centered during its 760 ms exit animation.
    if (!ended && lastCue && currentTime >= lastCue.end) return cues.length - 1;
    return -1;
  }, [cues, currentTime, ended, lastCue]);
  const [browsing, setBrowsing] = useState(false);
  const [browseIndex, setBrowseIndex] = useState<number | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const browseTimer = useRef<number | null>(null);
  const activeRef = useRef<HTMLButtonElement | null>(null);
  const countdown = firstCue && currentTime < firstCue.start && firstCue.start - currentTime <= 3
    ? Math.max(1, Math.ceil(firstCue.start - currentTime))
    : null;

  const focusCue = (index: number, behavior: ScrollBehavior = 'smooth') => {
    const list = listRef.current;
    const item = list?.querySelector<HTMLButtonElement>(`[data-cue-index="${index}"]`);
    if (!list || !item) return;
    list.scrollTo({ top: item.offsetTop - list.clientHeight / 2 + item.offsetHeight / 2, behavior });
  };

  const leaveBrowseMode = () => {
    if (browseTimer.current !== null) window.clearTimeout(browseTimer.current);
    browseTimer.current = null;
    setBrowsing(false);
    setBrowseIndex(null);
  };

  const enterBrowseMode = () => {
    setBrowsing(true);
    if (browseTimer.current !== null) window.clearTimeout(browseTimer.current);
    browseTimer.current = window.setTimeout(() => {
      setBrowsing(false);
      setBrowseIndex(null);
      browseTimer.current = null;
    }, 3000);
  };

  useEffect(() => {
    if (!visible || browsing || activeIndex < 0) return;
    focusCue(activeIndex);
  }, [activeIndex, browsing, visible]);

  useEffect(() => {
    if (!lastCue) return;
    if (currentTime < lastCue.end) {
      setEnded(false);
      return;
    }
    const timer = window.setTimeout(() => setEnded(true), 760);
    return () => window.clearTimeout(timer);
  }, [currentTime, lastCue]);

  useEffect(() => () => {
    if (browseTimer.current !== null) window.clearTimeout(browseTimer.current);
  }, []);

  if (!visible || !cues.length) return null;
  const selectedIndex = browsing ? browseIndex : activeIndex;
  return createPortal(
    <aside className={`gs-transcript-panel ${browsing ? 'is-browsing' : 'is-following'}`} aria-label="Транскрипция">
      <div className="gs-player-section-title"><Captions size={15} /> Транскрипция <span>{cues.length} фраз</span></div>
      <div
        ref={listRef}
        className="gs-transcript-list"
        onWheel={enterBrowseMode}
        onScroll={() => {
          if (!browsing || !listRef.current) return;
          const list = listRef.current;
          const center = list.getBoundingClientRect().top + list.clientHeight / 2;
          let nearest = 0;
          let nearestDistance = Number.POSITIVE_INFINITY;
          list.querySelectorAll<HTMLButtonElement>('[data-cue-index]').forEach((item) => {
            const rect = item.getBoundingClientRect();
            const distance = Math.abs(rect.top + rect.height / 2 - center);
            if (distance < nearestDistance) {
              nearestDistance = distance;
              nearest = Number(item.dataset.cueIndex);
            }
          });
          setBrowseIndex(nearest);
          enterBrowseMode();
        }}
      >
        {countdown !== null && activeIndex < 0 && !browsing && (
          <div className="gs-transcript-countdown" key={countdown}>{countdown}</div>
        )}
        {cues.map((cue, index) => {
          const distance = selectedIndex < 0 || selectedIndex === null ? 99 : Math.abs(index - selectedIndex);
          const isCurrent = !browsing && index === activeIndex;
          return (
            <button
              key={cue.start + '-' + index}
              ref={isCurrent ? activeRef : null}
              type="button"
              data-cue-index={index}
              data-distance={Math.min(distance, 4)}
              className={`${isCurrent ? 'active' : ''} ${ended && !browsing ? 'is-ended' : ''}`}
              aria-current={isCurrent ? 'true' : undefined}
              onClick={() => {
                leaveBrowseMode();
                remote.seek(cue.start);
                focusCue(index);
              }}
            >
              <time>{formatTime(cue.start)}</time>
              <span>{cue.text}</span>
            </button>
          );
        })}
      </div>
    </aside>,
    host,
  );
}

function AudioTimeline() {
  const currentTime = useMediaState('currentTime');
  const duration = useMediaState('duration');
  const remote = useMediaRemote();
  const safeDuration = Number.isFinite(duration) ? Math.max(0, duration) : 0;
  const progress = safeDuration > 0 ? Math.min(100, currentTime / safeDuration * 100) : 0;
  return (
    <div className="gs-audio-timeline">
      <input
        aria-label="Позиция воспроизведения"
        type="range"
        min={0}
        max={safeDuration || 1}
        step={0.1}
        value={Math.min(currentTime, safeDuration || 0)}
        style={{ '--gs-audio-progress': progress + '%' } as CSSProperties}
        onChange={(event) => remote.seek(Number(event.currentTarget.value))}
        disabled={!safeDuration}
      />
      <div><time>{formatTime(currentTime)}</time><time>{formatTime(safeDuration)}</time></div>
    </div>
  );
}

function AudioEffects({ rootRef, host }: { rootRef: RefObject<HTMLDivElement | null>; host: HTMLDivElement }) {
  const canPlay = useMediaState('canPlay');
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const [bass, setBass] = useState(0);
  const [boost, setBoost] = useState(0);
  const graphRef = useRef<AudioGraph | null>(null);

  useEffect(() => {
    if (!canPlay) return;
    const element = rootRef.current?.querySelector('audio');
    if (!element) return;
    let graph = graphRef.current ?? audioGraphs.get(element);
    if (!graph && !voiceEnabled && bass === 0 && boost === 0) return;
    if (!graph) {
      const context = new AudioContext();
      const source = context.createMediaElementSource(element);
      const highPass = context.createBiquadFilter();
      highPass.type = 'highpass';
      highPass.frequency.value = 75;
      const voice = context.createBiquadFilter();
      voice.type = 'peaking';
      voice.frequency.value = 2500;
      voice.Q.value = 1.05;
      const bassFilter = context.createBiquadFilter();
      bassFilter.type = 'lowshelf';
      bassFilter.frequency.value = 110;
      const compressor = context.createDynamicsCompressor();
      compressor.threshold.value = -12;
      compressor.knee.value = 18;
      compressor.ratio.value = 4;
      compressor.attack.value = 0.004;
      compressor.release.value = 0.22;
      const gain = context.createGain();
      source.connect(highPass).connect(voice).connect(bassFilter).connect(compressor).connect(gain).connect(context.destination);
      graph = { context, source, element, highPass, voice, bass: bassFilter, compressor, gain };
      audioGraphs.set(element, graph);
    }
    graphRef.current = graph;
    if (graph.context.state === 'suspended') void graph.context.resume();
    graph.highPass.frequency.setTargetAtTime(voiceEnabled ? 75 : 10, graph.context.currentTime, 0.08);
    graph.voice.gain.setTargetAtTime(voiceEnabled ? 3.5 : 0, graph.context.currentTime, 0.08);
    graph.bass.gain.setTargetAtTime(bass, graph.context.currentTime, 0.08);
    graph.gain.gain.setTargetAtTime(1 + boost / 100, graph.context.currentTime, 0.08);
  }, [bass, boost, canPlay, rootRef, voiceEnabled]);

  useEffect(() => () => {
    const graph = graphRef.current;
    if (!graph) return;
    graph.source.disconnect();
    audioGraphs.delete(graph.element);
    graph.highPass.disconnect();
    graph.voice.disconnect();
    graph.bass.disconnect();
    graph.compressor.disconnect();
    graph.gain.disconnect();
    void graph.context.close();
    graphRef.current = null;
  }, []);

  return createPortal(
    <div className="gs-audio-effects">
      <div className="gs-player-section-title"><Sparkles size={14} /> Аудиоэффекты</div>
      <label className="gs-effect-toggle"><input type="checkbox" checked={voiceEnabled} onChange={(event) => setVoiceEnabled(event.currentTarget.checked)} /> Чёткий голос <small>фильтр 2.5 кГц</small></label>
      <label className="gs-effect-range">Басы <output>{bass > 0 ? '+' : ''}{bass} dB</output><input type="range" min="-6" max="9" step="1" value={bass} onChange={(event) => setBass(Number(event.currentTarget.value))} /></label>
      <label className="gs-effect-range">Усиление <output>{boost}%</output><input type="range" min="0" max="35" step="1" value={boost} onChange={(event) => setBoost(Number(event.currentTarget.value))} /></label>
    </div>,
    host,
  );
}

export function SmartAudioPlayer({ src, title, artist, album, cover, metadata = [], cues = [], className = '' }: SmartAudioPlayerProps) {
  const { prefs } = useI18n();
  const mediaSource = useAuthenticatedMediaSource(src);
  const [transcriptVisible, setTranscriptVisible] = useState(false);
  const [transcriptHost, setTranscriptHost] = useState<HTMLDivElement | null>(null);
  const [effectsHost, setEffectsHost] = useState<HTMLDivElement | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const hasTranscript = cues.length > 0;
  return (
    <div ref={rootRef} className={`gs-smart-audio ${transcriptVisible && hasTranscript ? 'has-transcript' : ''} ${className}`}>
      <div className="gs-audio-main">
        <div className="gs-audio-artwork">
          {cover ? <img src={cover} alt="" /> : <div className="gs-audio-artwork-placeholder"><Music2 size={54} /></div>}
        </div>
        <div className="gs-audio-heading">
          <span className="eyebrow">АУДИО</span>
          <h2>{title}</h2>
          <p>{[artist, album].filter(Boolean).join(' · ') || 'Исполнитель не указан'}</p>
          {metadata.length > 0 && <div className="gs-audio-metadata">{metadata.map((item) => <span key={item}>{item}</span>)}</div>}
        </div>
        {mediaSource.url ? (
          <MediaPlayer key={mediaSource.attempt} className="gs-audio-media" title={title} src={mediaSource.url} viewType="audio" streamType="on-demand" playsInline preload="metadata">
            <MediaProvider />
            <DefaultAudioLayout icons={defaultLayoutIcons} colorScheme={prefs.theme} />
            <AudioTimeline />
            {effectsHost && <AudioEffects rootRef={rootRef} host={effectsHost} />}
            {hasTranscript && transcriptHost && <TranscriptPanel cues={cues} visible={transcriptVisible} host={transcriptHost} />}
          </MediaPlayer>
        ) : (
          <div className="gs-media-source-state" role={mediaSource.error ? 'alert' : 'status'}>
            {mediaSource.error ? <><span>{mediaSource.error}</span><button type="button" onClick={mediaSource.retry}>Повторить загрузку</button></> : <><AudioLines size={22} /><span>Загрузка аудио{mediaSource.progress !== null && mediaSource.progress > 0 ? ` · ${mediaSource.progress}%` : '…'}</span></>}
          </div>
        )}
        <div ref={setEffectsHost} className="gs-audio-effects-host" />
        {hasTranscript && (
          <button className={`gs-cc-toggle ${transcriptVisible ? 'active' : ''}`} type="button" aria-pressed={transcriptVisible} onClick={() => setTranscriptVisible((visible) => !visible)}>
            <Captions size={16} /> {transcriptVisible ? 'Скрыть текст' : 'CC · Текст'}
          </button>
        )}
      </div>
      {hasTranscript && <div ref={setTranscriptHost} className="gs-transcript-host" aria-hidden={!transcriptVisible} />}
    </div>
  );
}
