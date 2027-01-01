// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { MediaPlayer, MediaProvider, useMediaRemote, useMediaState } from '@vidstack/react';
import { DefaultAudioLayout, defaultLayoutIcons } from '@vidstack/react/player/layouts/default';
import { AudioLines, Captions, Music2, Sparkles } from 'lucide-react';
import type { TranscriptCue } from '../lib/mediaSubtitles';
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

function TranscriptPanel({ cues, visible, host }: { cues: TranscriptCue[]; visible: boolean; host: HTMLDivElement }) {
  const currentTime = useMediaState('currentTime');
  const remote = useMediaRemote();
  const activeIndex = useMemo(
    () => cues.findIndex((cue, index) => currentTime >= cue.start && (currentTime < cue.end || index === cues.length - 1)),
    [cues, currentTime],
  );
  const activeRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    activeRef.current?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }, [activeIndex]);
  if (!visible || !cues.length) return null;
  return createPortal(
    <aside className="gs-transcript-panel" aria-label="Транскрипция">
      <div className="gs-player-section-title"><Captions size={15} /> Транскрипция <span>{cues.length} фраз</span></div>
      <div className="gs-transcript-list">
        {cues.map((cue, index) => (
          <button
            key={cue.start + '-' + index}
            ref={index === activeIndex ? activeRef : null}
            type="button"
            className={index === activeIndex ? 'active' : ''}
            aria-current={index === activeIndex ? 'true' : undefined}
            onClick={() => remote.seek(cue.start)}
          >
            <time>{formatTime(cue.start)}</time>
            <span>{cue.text}</span>
          </button>
        ))}
      </div>
    </aside>,
    host,
  );
}

function formatTime(seconds: number): string {
  const value = Math.max(0, Math.floor(seconds));
  return Math.floor(value / 60) + ':' + String(value % 60).padStart(2, '0');
}

function AudioEffects({ rootRef }: { rootRef: RefObject<HTMLDivElement | null> }) {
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

  return (
    <div className="gs-audio-effects">
      <div className="gs-player-section-title"><Sparkles size={14} /> Аудиоэффекты</div>
      <label className="gs-effect-toggle"><input type="checkbox" checked={voiceEnabled} onChange={(event) => setVoiceEnabled(event.currentTarget.checked)} /> Чёткий голос <small>фильтр 2.5 кГц</small></label>
      <label className="gs-effect-range">Басы <output>{bass > 0 ? '+' : ''}{bass} dB</output><input type="range" min="-6" max="9" step="1" value={bass} onChange={(event) => setBass(Number(event.currentTarget.value))} /></label>
      <label className="gs-effect-range">Усиление <output>{boost}%</output><input type="range" min="0" max="35" step="1" value={boost} onChange={(event) => setBoost(Number(event.currentTarget.value))} /></label>
    </div>
  );
}

function AudioPlaybackClock() {
  const currentTime = useMediaState('currentTime');
  return <span className="gs-audio-clock" aria-live="off">{formatTime(currentTime)}</span>;
}

export function SmartAudioPlayer({ src, title, artist, album, cover, metadata = [], cues = [], className = '' }: SmartAudioPlayerProps) {
  const { prefs } = useI18n();
  const [transcriptVisible, setTranscriptVisible] = useState(false);
  const [transcriptHost, setTranscriptHost] = useState<HTMLDivElement | null>(null);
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
        <MediaPlayer className="gs-audio-media" title={title} src={src} viewType="audio" streamType="on-demand" playsInline>
          <MediaProvider />
          <DefaultAudioLayout icons={defaultLayoutIcons} colorScheme={prefs.theme} />
          <AudioEffects rootRef={rootRef} />
          <AudioPlaybackClock />
          {hasTranscript && transcriptHost && <TranscriptPanel cues={cues} visible={transcriptVisible} host={transcriptHost} />}
        </MediaPlayer>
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
