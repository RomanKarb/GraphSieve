// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { MediaPlayer, MediaProvider, useMediaRemote, useMediaState } from '@vidstack/react';
import { DefaultAudioLayout, defaultLayoutIcons } from '@vidstack/react/player/layouts/default';
import { AudioLines, Captions, Music2, Sparkles, SlidersHorizontal, Waves, X } from 'lucide-react';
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
  filters: BiquadFilterNode[];
  compressor: DynamicsCompressorNode;
  convolver: ConvolverNode;
  reverbGain: GainNode;
  delay: DelayNode;
  delayFeedback: GainNode;
  delayGain: GainNode;
  dryGain: GainNode;
  output: GainNode;
}
const audioGraphs = new WeakMap<HTMLMediaElement, AudioGraph>();
const EQ_BANDS = [60, 120, 250, 500, 1000, 2000, 4000, 8000, 12000, 16000];
const EQ_LABELS = ['60', '120', '250', '500', '1k', '2k', '4k', '8k', '12k', '16k'];
const AUDIO_SETTINGS_KEY = 'graphsieve:audio-effects:v1';
interface AudioSettings {
  preset: string;
  bands: number[];
  reverb: number;
  echo: number;
  voice: boolean;
  compression: boolean;
}
const DEFAULT_AUDIO_SETTINGS: AudioSettings = {
  preset: 'flat', bands: EQ_BANDS.map(() => 0), reverb: 0, echo: 0, voice: false, compression: true,
};
function loadAudioSettings(): AudioSettings {
  try {
    const raw = window.localStorage.getItem(AUDIO_SETTINGS_KEY);
    if (!raw) return DEFAULT_AUDIO_SETTINGS;
    const value = JSON.parse(raw) as Partial<AudioSettings>;
    return {
      preset: typeof value.preset === 'string' ? value.preset : 'flat',
      bands: Array.isArray(value.bands) && value.bands.length === EQ_BANDS.length
        ? value.bands.map((band) => Math.max(-12, Math.min(12, Number(band) || 0)))
        : DEFAULT_AUDIO_SETTINGS.bands,
      reverb: Math.max(0, Math.min(100, Number(value.reverb) || 0)),
      echo: Math.max(0, Math.min(100, Number(value.echo) || 0)),
      voice: Boolean(value.voice),
      compression: value.compression !== false,
    };
  } catch { return DEFAULT_AUDIO_SETTINGS; }
}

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
  const endCountdown = lastCue && currentTime >= lastCue.end && currentTime - lastCue.end < 3
    ? Math.max(1, Math.ceil(3 - (currentTime - lastCue.end)))
    : null;
  const hasStarted = Boolean(firstCue && currentTime >= firstCue.start);
  const hasEnded = Boolean(lastCue && currentTime >= lastCue.end);

  const focusCue = (index: number, behavior: ScrollBehavior = 'smooth') => {
    const list = listRef.current;
    const item = list?.querySelector<HTMLButtonElement>(`[data-cue-index="${index}"]`);
    if (!list || !item) return;
    const listRect = list.getBoundingClientRect();
    const itemRect = item.getBoundingClientRect();
    const delta = itemRect.top + itemRect.height / 2 - (listRect.top + listRect.height / 2);
    list.scrollTo({ top: list.scrollTop + delta, behavior });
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
    <aside className={`gs-transcript-panel ${browsing ? 'is-browsing' : 'is-following'} ${hasStarted ? 'has-started' : ''} ${hasEnded ? 'has-ended' : ''}`} aria-label="Транскрипция">
      <div className="gs-player-section-title"><Captions size={15} /> Транскрипция <span>{cues.length} фраз</span></div>
      <div className="gs-transcript-stage">
      <div
        ref={listRef}
        className="gs-transcript-list"
        onWheel={enterBrowseMode}
        onPointerDown={(event) => {
          // Dragging the native scrollbar must enter the same cue-browsing mode as the wheel.
          if (event.target === listRef.current) enterBrowseMode();
        }}
        onScroll={() => {
          if (!listRef.current) return;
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
          if (browsing) enterBrowseMode();
        }}
      >
        {(endCountdown !== null || (countdown !== null && activeIndex < 0)) && !browsing && (
          <div className={`gs-transcript-countdown ${endCountdown !== null ? 'is-end-countdown' : ''}`} key={endCountdown ?? countdown}>
            {endCountdown ?? countdown}
          </div>
        )}
        {cues.map((cue, index) => {
          const distance = selectedIndex === null || selectedIndex < 0 ? 99 : Math.abs(index - selectedIndex);
          const isCurrent = !browsing && index === activeIndex;
          return (
            <button
              key={cue.start + '-' + index}
              ref={isCurrent ? activeRef : null}
              type="button"
              data-cue-index={index}
              data-distance={Math.min(distance, 4)}
              data-side={index < (selectedIndex ?? activeIndex) ? 'before' : 'after'}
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
      <div className="gs-transcript-focus-frame" aria-hidden="true" />
      </div>
    </aside>,
    host,
  );
}

function AudioEffects({ rootRef, host }: { rootRef: RefObject<HTMLDivElement | null>; host: HTMLDivElement | null }) {
  const canPlay = useMediaState('canPlay');
  const [expanded, setExpanded] = useState(false);
  const [tab, setTab] = useState<'equalizer' | 'effects'>('equalizer');
  const [settings, setSettings] = useState<AudioSettings>(loadAudioSettings);
  const { preset, bands, reverb, echo, voice, compression } = settings;
  const setPreset = (value: string) => setSettings((current) => ({ ...current, preset: value }));
  const setBands = (value: number[] | ((current: number[]) => number[])) =>
    setSettings((current) => ({ ...current, bands: typeof value === 'function' ? value(current.bands) : value }));
  const setReverb = (value: number) => setSettings((current) => ({ ...current, reverb: value }));
  const setEcho = (value: number) => setSettings((current) => ({ ...current, echo: value }));
  const setVoice = (value: boolean) => setSettings((current) => ({ ...current, voice: value }));
  const setCompression = (value: boolean) => setSettings((current) => ({ ...current, compression: value }));
  const graphRef = useRef<AudioGraph | null>(null);

  useEffect(() => {
    try { window.localStorage.setItem(AUDIO_SETTINGS_KEY, JSON.stringify(settings)); } catch { /* storage may be disabled */ }
  }, [settings]);

  useEffect(() => {
    if (!canPlay) return;
    const element = rootRef.current?.querySelector('audio');
    if (!element) return;
    let graph = graphRef.current ?? audioGraphs.get(element);
    if (!graph) {
      const context = new AudioContext();
      const source = context.createMediaElementSource(element);
      const filters = EQ_BANDS.map((frequency) => {
        const filter = context.createBiquadFilter();
        filter.type = 'peaking';
        filter.frequency.value = frequency;
        filter.Q.value = 1.15;
        return filter;
      });
      const compressor = context.createDynamicsCompressor();
      compressor.threshold.value = -18;
      compressor.knee.value = 20;
      compressor.ratio.value = 3;
      compressor.attack.value = 0.006;
      compressor.release.value = 0.24;
      const convolver = context.createConvolver();
      const impulseLength = Math.floor(context.sampleRate * 1.8);
      const impulse = context.createBuffer(2, impulseLength, context.sampleRate);
      for (let channel = 0; channel < 2; channel++) {
        const data = impulse.getChannelData(channel);
        for (let i = 0; i < impulseLength; i++) data[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / impulseLength, 2.4);
      }
      convolver.buffer = impulse;
      const dryGain = context.createGain();
      dryGain.gain.value = 1;
      const reverbGain = context.createGain();
      reverbGain.gain.value = 0;
      const delay = context.createDelay(1);
      delay.delayTime.value = 0.24;
      const delayFeedback = context.createGain();
      delayFeedback.gain.value = 0.28;
      const delayGain = context.createGain();
      delayGain.gain.value = 0;
      const output = context.createGain();
      source.connect(filters[0]);
      filters.forEach((filter, index) => { if (index < filters.length - 1) filter.connect(filters[index + 1]); });
      const lastFilter = filters[filters.length - 1];
      lastFilter.connect(compressor);
      compressor.connect(dryGain).connect(output);
      compressor.connect(convolver).connect(reverbGain).connect(output);
      compressor.connect(delay).connect(delayGain).connect(output);
      delay.connect(delayFeedback).connect(delay);
      output.connect(context.destination);
      graph = { context, source, element, filters, compressor, convolver, reverbGain, delay, delayFeedback, delayGain, dryGain, output };
      audioGraphs.set(element, graph);
    }
    graphRef.current = graph;
    // Do not try to unlock Web Audio outside a user gesture. The media element's
    // play/pointer events below resume the context after the user interacts.
    bands.forEach((value, index) => graph!.filters[index].gain.setTargetAtTime(value, graph!.context.currentTime, 0.06));
    graph.compressor.threshold.setTargetAtTime(compression ? -18 : 0, graph.context.currentTime, 0.08);
    graph.compressor.ratio.setTargetAtTime(compression ? 3 : 1, graph.context.currentTime, 0.08);
    graph.reverbGain.gain.setTargetAtTime(reverb / 100 * 0.42, graph.context.currentTime, 0.12);
    graph.delayGain.gain.setTargetAtTime(echo / 100 * 0.34, graph.context.currentTime, 0.12);
    graph.delayFeedback.gain.setTargetAtTime(0.12 + echo / 100 * 0.38, graph.context.currentTime, 0.12);
    const voiceFilter = graph.filters[5];
    voiceFilter.gain.setTargetAtTime(bands[5] + (voice ? 3.5 : 0), graph.context.currentTime, 0.08);
    graph.filters[0].gain.setTargetAtTime(bands[0] + (voice ? -1.5 : 0), graph.context.currentTime, 0.08);
  }, [bands, canPlay, compression, echo, reverb, rootRef, voice]);

  useEffect(() => {
    const root = rootRef.current;
    const element = root?.querySelector('audio');
    const graph = graphRef.current;
    if (!root || !element || !graph) return;
    const resume = () => {
      if (graph.context.state === 'suspended') void graph.context.resume().catch(() => undefined);
    };
    root.addEventListener('pointerdown', resume, true);
    root.addEventListener('keydown', resume, true);
    element.addEventListener('play', resume);
    return () => {
      root.removeEventListener('pointerdown', resume, true);
      root.removeEventListener('keydown', resume, true);
      element.removeEventListener('play', resume);
    };
  }, [canPlay, rootRef]);

  useEffect(() => () => {
    const graph = graphRef.current;
    if (!graph) return;
    graph.source.disconnect();
    graph.filters.forEach((filter) => filter.disconnect());
    graph.compressor.disconnect();
    graph.convolver.disconnect();
    graph.reverbGain.disconnect();
    graph.delay.disconnect();
    graph.delayFeedback.disconnect();
    graph.delayGain.disconnect();
    graph.dryGain.disconnect();
    graph.output.disconnect();
    audioGraphs.delete(graph.element);
    void graph.context.close();
    graphRef.current = null;
  }, []);

  const setBand = (index: number, value: number) => {
    setBands((current) => current.map((item, i) => i === index ? value : item));
    setPreset('custom');
  };
  const applyPreset = (value: string) => {
    const presets: Record<string, number[]> = {
      flat: EQ_BANDS.map(() => 0),
      bass: [5, 4, 3, 1, 0, -1, -1, 0, 1, 1],
      vocal: [-2, -1, 0, 1, 3, 4, 3, 1, 0, -1],
      electronic: [4, 3, 1, 0, -1, 1, 2, 3, 3, 2],
      acoustic: [2, 1, 0, 1, 2, 2, 1, 2, 2, 1],
    };
    setBands(presets[value] ?? presets.flat);
    setPreset(value);
  };

  if (!host) return null;
  return createPortal(
    <section className={`gs-audio-effects ${expanded ? 'is-expanded' : ''}`}>
      <button className={`gs-effects-trigger ${expanded ? 'active' : ''}`} type="button" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>
        <Sparkles size={15} /> Аудиоэффекты <span>{expanded ? 'Свернуть' : 'Настроить звук'}</span>
        {expanded ? <X size={15} /> : <SlidersHorizontal size={15} />}
      </button>
      {expanded && (
        <div className="gs-effects-content">
          <div className="gs-effects-tabs" role="tablist" aria-label="Настройки звука">
            <button type="button" role="tab" aria-selected={tab === 'equalizer'} className={tab === 'equalizer' ? 'active' : ''} onClick={() => setTab('equalizer')}><SlidersHorizontal size={14} /> Эквалайзер</button>
            <button type="button" role="tab" aria-selected={tab === 'effects'} className={tab === 'effects' ? 'active' : ''} onClick={() => setTab('effects')}><Waves size={14} /> Эффекты</button>
          </div>
          {tab === 'equalizer' ? (
            <div className="gs-eq-panel">
              <div className="gs-eq-toolbar">
                <label>Пресет <select value={preset} onChange={(event) => applyPreset(event.currentTarget.value)}><option value="flat">Flat</option><option value="bass">Bass Boost</option><option value="vocal">Vocal</option><option value="electronic">Electronic</option><option value="acoustic">Acoustic</option><option value="custom">Custom</option></select></label>
                <button type="button" onClick={() => applyPreset('flat')}>Сбросить</button>
              </div>
              <div className="gs-eq-bands">
                {EQ_BANDS.map((frequency, index) => (
                  <label className="gs-eq-band" key={frequency}>
                    <output>{bands[index] > 0 ? '+' : ''}{bands[index]} dB</output>
                    <input aria-label={`Эквалайзер ${frequency} Гц`} type="range" min="-12" max="12" step="1" value={bands[index]} onChange={(event) => setBand(index, Number(event.currentTarget.value))} />
                    <span>{EQ_LABELS[index]}</span>
                  </label>
                ))}
              </div>
            </div>
          ) : (
            <div className="gs-effects-grid">
              <label className="gs-effect-card"><span><b>Пространство</b><small>Алгоритмическая реверберация</small></span><output>{reverb}%</output><input type="range" min="0" max="100" value={reverb} onChange={(event) => setReverb(Number(event.currentTarget.value))} /></label>
              <label className="gs-effect-card"><span><b>Эхо</b><small>Задержка с обратной связью</small></span><output>{echo}%</output><input type="range" min="0" max="100" value={echo} onChange={(event) => setEcho(Number(event.currentTarget.value))} /></label>
              <label className="gs-effect-card"><span><b>Чёткий голос</b><small>Подъём присутствия речи</small></span><input type="checkbox" checked={voice} onChange={(event) => setVoice(event.currentTarget.checked)} /></label>
              <label className="gs-effect-card"><span><b>Компрессор</b><small>Выравнивание динамики</small></span><input type="checkbox" checked={compression} onChange={(event) => setCompression(event.currentTarget.checked)} /></label>
              <p className="gs-effects-note">Обработка выполняется в реальном времени через Web Audio API. Эффекты применяются только к этому проигрывателю.</p>
            </div>
          )}
        </div>
      )}
    </section>,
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
            <AudioEffects rootRef={rootRef} host={effectsHost} />
            {hasTranscript && transcriptHost && <TranscriptPanel cues={cues} visible={transcriptVisible} host={transcriptHost} />}
          </MediaPlayer>
        ) : (
          <div className="gs-media-source-state" role={mediaSource.error ? 'alert' : 'status'}>
            {mediaSource.error ? <><span>{mediaSource.error}</span><button type="button" onClick={mediaSource.retry}>Повторить загрузку</button></> : <><AudioLines size={22} /><span>Загрузка аудио{mediaSource.progress !== null && mediaSource.progress > 0 ? ` · ${mediaSource.progress}%` : '…'}</span></>}
          </div>
        )}
        {mediaSource.url && <div ref={setEffectsHost} className="gs-audio-effects-host" />}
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
