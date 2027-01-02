// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import ForceGraph2D from 'react-force-graph-2d';
import { forceCollide } from 'd3-force';
import {
  CalendarDays, ChevronRight, Database, Eye, FolderOpen, Image as ImageIcon,
  MapPin, Maximize2, Network, Play, RefreshCw, Search, Share2, SlidersHorizontal,
  Sparkles, Square, Tag, Users, Video, X, ZoomIn,
} from 'lucide-react';
import { api } from '../lib/api';

type GraphNode = {
  id: string;
  kind: string;
  label: string;
  description?: string;
  media_id?: number;
  media_type?: string;
  path?: string;
  thumbnail_url?: string;
  content_url?: string;
  tags?: string[];
  objects?: string[];
  size_value?: number;
  x?: number;
  y?: number;
  fx?: number;
  fy?: number;
  [key: string]: any;
};
type GraphLink = {
  id: string;
  source: string | GraphNode;
  target: string | GraphNode;
  kind: string;
  weight: number;
  label?: string;
};
type GraphPayload = {
  nodes: GraphNode[];
  links: GraphLink[];
  catalogs?: { id: number; name: string; path: string }[];
  stats?: Record<string, number>;
  truncated?: boolean;
  [key: string]: any;
};

const LAYERS = [
  { key: 'tags', label: 'Теги', icon: Tag },
  { key: 'groups', label: 'Группы', icon: Network },
  { key: 'events', label: 'События', icon: CalendarDays },
  { key: 'faces', label: 'Лица', icon: Users },
  { key: 'locations', label: 'Места', icon: MapPin },
  { key: 'entities', label: 'Объекты', icon: Eye },
  { key: 'similar', label: 'Похожие', icon: Share2 },
] as const;

const ForceGraphCanvas: any = ForceGraph2D;

const COLORS: Record<string, string> = {
  media: '#8fa8d8',
  group: '#d58a48',
  event: '#f0a35e',
  tag: '#e5b66f',
  person: '#e879a8',
  location: '#5cb6d2',
  entity: '#65c4a4',
};

const idOf = (value: string | GraphNode | undefined) =>
  typeof value === 'string' ? value : value?.id || '';

function getCanvasPoint(ctx: CanvasRenderingContext2D, x: number, y: number) {
  try {
    const matrix = ctx.getTransform();
    const point = {
      x: matrix.a * x + matrix.c * y + matrix.e,
      y: matrix.b * x + matrix.d * y + matrix.f,
    };
    return Number.isFinite(point.x) && Number.isFinite(point.y) ? point : null;
  } catch {
    return null;
  }
}

function getCanvasViewportPadding(ctx: CanvasRenderingContext2D) {
  return Math.max(72, Math.min(180, Math.min(ctx.canvas.width, ctx.canvas.height) * 0.08));
}

function pointIntersectsCanvas(
  point: { x: number; y: number } | null,
  ctx: CanvasRenderingContext2D,
  radius = 0,
) {
  if (!point) return true;
  const padding = getCanvasViewportPadding(ctx) + Math.max(0, radius);
  return point.x >= -padding
    && point.x <= ctx.canvas.width + padding
    && point.y >= -padding
    && point.y <= ctx.canvas.height + padding;
}

function segmentIntersectsCanvas(
  start: { x: number; y: number } | null,
  end: { x: number; y: number } | null,
  ctx: CanvasRenderingContext2D,
) {
  if (!start || !end) return true;
  const padding = getCanvasViewportPadding(ctx);
  const left = -padding;
  const top = -padding;
  const right = ctx.canvas.width + padding;
  const bottom = ctx.canvas.height + padding;
  if (
    (start.x >= left && start.x <= right && start.y >= top && start.y <= bottom)
    || (end.x >= left && end.x <= right && end.y >= top && end.y <= bottom)
  ) return true;

  // Liang-Barsky segment clipping retains links crossing the canvas even if
  // both endpoints are outside the visible rectangle.
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  let t0 = 0;
  let t1 = 1;
  const clip = (p: number, q: number) => {
    if (p === 0) return q >= 0;
    const ratio = q / p;
    if (p < 0) {
      if (ratio > t1) return false;
      t0 = Math.max(t0, ratio);
    } else {
      if (ratio < t0) return false;
      t1 = Math.min(t1, ratio);
    }
    return true;
  };
  return clip(-dx, start.x - left)
    && clip(dx, right - start.x)
    && clip(-dy, start.y - top)
    && clip(dy, bottom - start.y)
    && t0 <= t1;
}

export function Graph({ askConfirm }: any) {
  const fgRef = useRef<any>(null);
  const canvasRef = useRef<HTMLDivElement | null>(null);
  const imageCache = useRef<Map<string, HTMLImageElement>>(new Map());
  const savedPositions = useRef<Map<string, { x: number; y: number }>>(new Map());
  const requestSequence = useRef(0);
  const initialCameraApplied = useRef(false);
  const initialCameraTicks = useRef(0);

  const [network, setNetwork] = useState<GraphPayload>({ nodes: [], links: [] });
  const [loading, setLoading] = useState(false);
  const [graphError, setGraphError] = useState('');
  const [catalogPath, setCatalogPath] = useState('');
  const [limit, setLimit] = useState(120);
  const [depth, setDepth] = useState(3);
  const [includeSingleFaces, setIncludeSingleFaces] = useState(false);
  const [layers, setLayers] = useState<Record<string, boolean>>({
    tags: true, groups: true, events: true, faces: true,
    locations: true, entities: true, similar: true,
  });
  const [search, setSearch] = useState('');
  const [hovered, setHovered] = useState<GraphNode | null>(null);
  const [selected, setSelected] = useState<GraphNode | null>(null);
  const [canvasHeight, setCanvasHeight] = useState(() => Math.max(510, Math.round(window.innerHeight * 0.68)));
  const [canvasWidth, setCanvasWidth] = useState(1000);
  const [buildStatus, setBuildStatus] = useState<any>({ status: 'idle', active: false, processed: 0, total: 0 });
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');

  const graphData = useMemo(() => ({
    nodes: (network.nodes || []).map((node) => ({
      ...node,
      ...(savedPositions.current.has(node.id) ? savedPositions.current.get(node.id) : {}),
    })),
    links: (network.links || []).map((link) => ({ ...link })),
  }), [network]);

  const neighbors = useMemo(() => {
    const ids = new Set<string>();
    const edgeIds = new Set<string>();
    if (!hovered) return { ids, edgeIds };
    ids.add(hovered.id);
    for (const link of graphData.links) {
      const source = idOf(link.source);
      const target = idOf(link.target);
      if (source === hovered.id || target === hovered.id) {
        ids.add(source);
        ids.add(target);
        edgeIds.add(link.id);
      }
    }
    return { ids, edgeIds };
  }, [hovered, graphData.links]);

  const selectedNeighbors = useMemo(() => {
    if (!selected) return [];
    const result: { node: GraphNode; relation: string; weight: number }[] = [];
    const seen = new Set<string>();
    for (const link of graphData.links) {
      const source = idOf(link.source);
      const target = idOf(link.target);
      const other = source === selected.id ? target : target === selected.id ? source : '';
      if (!other || seen.has(other)) continue;
      const node = network.nodes.find((item) => item.id === other);
      if (node) {
        seen.add(other);
        result.push({ node, relation: link.label || link.kind, weight: link.weight });
      }
    }
    return result.sort((a, b) => b.weight - a.weight).slice(0, 40);
  }, [selected, graphData.links, network.nodes]);

  const filteredSuggestions = useMemo(() => {
    const query = search.trim().toLocaleLowerCase();
    if (query.length < 2) return [];
    return network.nodes
      .filter((node) => `${node.label} ${node.path || ''}`.toLocaleLowerCase().includes(query))
      .slice(0, 7);
  }, [search, network.nodes]);

  const loadGraph = useCallback(async () => {
    const sequence = ++requestSequence.current;
    setLoading(true);
    setGraphError('');
    try {
      const result = await api.graphNetwork({
        catalog_path: catalogPath,
        limit,
        depth,
        include_tags: layers.tags,
        include_groups: layers.groups,
        include_events: layers.events,
        include_faces: layers.faces,
        include_single_faces: includeSingleFaces,
        include_locations: layers.locations,
        include_entities: layers.entities,
        include_similar: layers.similar,
      });
      if (sequence !== requestSequence.current) return;
      initialCameraApplied.current = false;
      initialCameraTicks.current = 0;
      setNetwork(result);
      setHovered(null);
      setSelected((previous) => previous ? (result.nodes || []).find((node: GraphNode) => node.id === previous.id) || null : null);
    } catch (error: any) {
      if (sequence === requestSequence.current) setGraphError(error.message || 'Не удалось загрузить граф знаний.');
    } finally {
      if (sequence === requestSequence.current) setLoading(false);
    }
  }, [catalogPath, depth, includeSingleFaces, layers, limit]);

  useEffect(() => { loadGraph(); }, [loadGraph]);

  useEffect(() => {
    const resize = () => setCanvasHeight(Math.max(460, Math.round(window.innerHeight * 0.68)));
    window.addEventListener('resize', resize);
    return () => window.removeEventListener('resize', resize);
  }, []);

  useEffect(() => {
    const element = canvasRef.current;
    if (!element || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver((entries) => {
      const width = Math.floor(entries[0]?.contentRect.width || 0);
      if (width > 0) setCanvasWidth(width);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const timer = window.setInterval(async () => {
      try {
        const next = await api.graphBuildStatus();
        setBuildStatus((previous: any) => {
          if (next.status !== previous.status || next.processed !== previous.processed) {
            window.setTimeout(() => loadGraph().catch(() => undefined), 0);
          }
          return next;
        });
      } catch {
        // The graph itself remains usable when the optional builder status is offline.
      }
    }, 2500);
    api.graphBuildStatus().then(setBuildStatus).catch(() => undefined);
    return () => window.clearInterval(timer);
  }, [loadGraph]);

  useEffect(() => {
    const graph = fgRef.current;
    if (!graph) return;
    graph.d3Force('charge')?.strength(-175);
    graph.d3Force('link')
      ?.distance((link: GraphLink) => link.kind === 'similar' ? 82 : 112)
      .strength((link: GraphLink) => link.kind === 'similar' ? 0.12 : 0.42);
    graph.d3Force('collide', forceCollide((node: GraphNode) => Number(node.size_value || 7) + 8).strength(0.88).iterations(2));
    graph.d3ReheatSimulation();
  }, [graphData]);

  const runBuild = async (payload: { resume?: boolean; incremental?: boolean }) => {
    setBusy(true);
    setMessage('');
    try {
      const result = await api.startGraphBuild(payload);
      setMessage(result.message || 'Построение запущено.');
      setBuildStatus(await api.graphBuildStatus());
      await loadGraph();
    } catch (error: any) {
      setMessage(error.message || 'Не удалось запустить построение.');
    } finally {
      setBusy(false);
    }
  };

  const stopBuild = async () => {
    setBusy(true);
    try {
      const result = await api.stopGraphBuild();
      setMessage(result.message || 'Останавливаю построение…');
      setBuildStatus(await api.graphBuildStatus());
    } catch (error: any) {
      setMessage(error.message || 'Не удалось остановить построение.');
    } finally {
      setBusy(false);
    }
  };

  const cleanup = async (legacy = false) => {
    const prompt = legacy
      ? 'Удалить старый плоский граф из Kuzu: устаревшие темы, каталоги, события, места, группы и связи? AI-иерархия сохранится.'
      : 'Удалить из Kuzu узлы медиафайлов, каталогов и AI-групп, которых больше нет в библиотеке? Исходные файлы и актуальные записи не затрагиваются.';
    if (!await askConfirm(prompt)) return;
    setBusy(true);
    try {
      const result = legacy ? await api.cleanupLegacyGraph() : await api.cleanupGraph();
      setMessage(legacy
        ? `Старый плоский граф очищен: ${result.removed_legacy_nodes || 0} узлов.`
        : `Очистка завершена: медиа — ${result.removed_media || 0}, каталоги — ${result.removed_catalogs || 0}, группы — ${result.removed_ai_clusters || 0}.`);
      await loadGraph();
    } catch (error: any) {
      setMessage(error.message || 'Не удалось очистить граф.');
    } finally {
      setBusy(false);
    }
  };

  const toggleLayer = (key: string) => setLayers((previous) => ({ ...previous, [key]: !previous[key] }));

  const focusNode = useCallback((node: GraphNode, open = true) => {
    const liveNode = graphData.nodes.find((item) => item.id === node.id) || node;
    if (typeof liveNode.x === 'number' && typeof liveNode.y === 'number') {
      fgRef.current?.centerAt(liveNode.x, liveNode.y, 650);
      fgRef.current?.zoom(liveNode.kind === 'media' ? 2.4 : 1.8, 650);
    }
    if (open) setSelected(node);
    setSearch('');
  }, [graphData.nodes]);

  const paintNode = useCallback((rawNode: GraphNode, ctx: CanvasRenderingContext2D, globalScale: number) => {
    const node = rawNode as GraphNode;
    const x = Number(node.x || 0);
    const y = Number(node.y || 0);
    const selectedNode = selected?.id === node.id;
    const hoveredNode = hovered?.id === node.id;
    const emphasized = selectedNode || hoveredNode;
    const detailed = globalScale >= 1.2 || emphasized;
    const radiusBase = node.kind === 'group' || node.kind === 'event'
      ? Number(node.size_value || 15)
      : node.kind === 'media' ? 10 : Number(node.size_value || 7);
    const radius = globalScale < 0.72 ? Math.min(radiusBase, 4.5) : radiusBase;
    const active = !hovered || neighbors.ids.has(node.id) || selectedNode;
    const color = COLORS[node.kind] || '#94a3b8';
    const screenPoint = getCanvasPoint(ctx, x, y);
    const screenRadius = radius * Math.max(0.01, globalScale);
    if (!emphasized && !pointIntersectsCanvas(screenPoint, ctx, screenRadius)) return;

    ctx.save();
    ctx.globalAlpha = active ? 1 : 0.14;

    if (node.kind === 'media') {
      ctx.beginPath();
      ctx.arc(x, y, radius, 0, Math.PI * 2);
      ctx.fillStyle = '#1b2638';
      if (detailed) {
        ctx.shadowColor = selectedNode ? '#f5f7ff' : color;
        ctx.shadowBlur = selectedNode ? 15 : 7;
      }
      ctx.fill();
      ctx.shadowBlur = 0;

      // Avoid creating image requests or drawing thumbnails while zoomed out.
      const url = detailed ? (node.thumbnail_url || '') : '';
      let thumbnail = url ? imageCache.current.get(url) : undefined;
      if (url && !thumbnail) {
        thumbnail = new window.Image();
        thumbnail.onload = () => fgRef.current?.refresh();
        thumbnail.onerror = () => imageCache.current.delete(url);
        imageCache.current.set(url, thumbnail);
        thumbnail.src = url;
      }
      if (thumbnail?.complete && thumbnail.naturalWidth > 0) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(x, y, Math.max(1, radius - 1), 0, Math.PI * 2);
        ctx.clip();
        const scale = Math.max((radius * 2) / thumbnail.width, (radius * 2) / thumbnail.height);
        const width = thumbnail.width * scale;
        const height = thumbnail.height * scale;
        ctx.drawImage(thumbnail, x - width / 2, y - height / 2, width, height);
        ctx.restore();
      } else {
        ctx.beginPath();
        ctx.arc(x, y, Math.max(1, radius - 1), 0, Math.PI * 2);
        ctx.fillStyle = node.media_type === 'video' ? '#3d5576' : '#2d405d';
        ctx.fill();
      }
      if (detailed) {
        ctx.beginPath();
        ctx.arc(x, y, radius, 0, Math.PI * 2);
        ctx.strokeStyle = selectedNode ? '#ffffff' : color;
        ctx.lineWidth = selectedNode ? 2.4 : 1.1;
        ctx.stroke();
      }
    } else {
      ctx.beginPath();
      if (!detailed) {
        // Low-detail mode collapses every semantic shape to a cheap point.
        ctx.arc(x, y, radius, 0, Math.PI * 2);
      } else if (node.kind === 'tag') {
        ctx.moveTo(x, y - radius);
        ctx.lineTo(x + radius, y);
        ctx.lineTo(x, y + radius);
        ctx.lineTo(x - radius, y);
        ctx.closePath();
      } else if (node.kind === 'entity') {
        ctx.moveTo(x, y - radius);
        ctx.lineTo(x + radius, y + radius * 0.8);
        ctx.lineTo(x - radius, y + radius * 0.8);
        ctx.closePath();
      } else if (node.kind === 'location') {
        ctx.roundRect(x - radius, y - radius, radius * 2, radius * 2, 4);
      } else if (node.kind === 'person') {
        for (let i = 0; i < 6; i++) {
          const angle = Math.PI / 3 * i - Math.PI / 6;
          const px = x + Math.cos(angle) * radius;
          const py = y + Math.sin(angle) * radius;
          if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        }
        ctx.closePath();
      } else {
        ctx.arc(x, y, radius, 0, Math.PI * 2);
      }
      if (detailed) {
        ctx.shadowColor = color;
        ctx.shadowBlur = node.kind === 'group' || node.kind === 'event' ? 20 : 6;
      }
      ctx.fillStyle = color;
      ctx.fill();
      ctx.shadowBlur = 0;
      if (detailed) {
        ctx.lineWidth = selectedNode ? 2.3 : 0.8;
        ctx.strokeStyle = selectedNode ? '#ffffff' : 'rgba(255,255,255,.42)';
        ctx.stroke();
      }
    }

    const showLabel = emphasized || (
      node.kind === 'group' || node.kind === 'event'
        ? globalScale >= 1.0
        : node.kind === 'media'
          ? globalScale >= 1.85
          : globalScale >= 1.35
    );
    if (showLabel) {
      const fontSize = Math.max(9, Math.min(13, 10.5 / Math.max(0.7, globalScale)));
      const label = String(node.label || '').length > 32 ? `${String(node.label).slice(0, 30)}…` : String(node.label || '');
      ctx.font = `600 ${fontSize}px Inter, system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      ctx.lineJoin = 'round';
      ctx.lineWidth = 3;
      ctx.strokeStyle = 'rgba(5,9,16,.88)';
      ctx.strokeText(label, x, y + radius + 4);
      ctx.fillStyle = node.kind === 'group' || node.kind === 'event' ? '#f3f5fb' : '#d4dbea';
      ctx.fillText(label, x, y + radius + 4);
    }
    ctx.restore();
  }, [hovered, neighbors.ids, selected]);

  const paintLinkColor = useCallback((rawLink: GraphLink) => {
    const link = rawLink as GraphLink;
    const source = idOf(link.source);
    const target = idOf(link.target);
    if (!hovered) return link.kind === 'similar' ? 'rgba(121,151,203,.13)' : 'rgba(148,163,184,.22)';
    if (neighbors.edgeIds.has(link.id)) {
      return link.kind === 'similar' ? 'rgba(146,185,255,.95)' : 'rgba(236,213,167,.95)';
    }
    return 'rgba(100,116,139,.035)';
  }, [hovered, neighbors.edgeIds]);

  const paintLink = useCallback((rawLink: GraphLink, ctx: CanvasRenderingContext2D, globalScale: number) => {
    const link = rawLink as GraphLink;
    const source = typeof link.source === 'string' ? null : link.source;
    const target = typeof link.target === 'string' ? null : link.target;
    if (!source || !target || typeof source.x !== 'number' || typeof source.y !== 'number'
      || typeof target.x !== 'number' || typeof target.y !== 'number') return;

    const start = getCanvasPoint(ctx, source.x, source.y);
    const end = getCanvasPoint(ctx, target.x, target.y);
    if (!segmentIntersectsCanvas(start, end, ctx)) return;

    ctx.save();
    ctx.strokeStyle = paintLinkColor(link);
    ctx.lineWidth = Math.max(
      0.35,
      Number(link.weight || 0.2) * (link.kind === 'similar' ? 1.15 : 1.7),
    ) / Math.max(0.01, globalScale);
    ctx.beginPath();
    ctx.moveTo(source.x, source.y);
    ctx.lineTo(target.x, target.y);
    ctx.stroke();
    ctx.restore();
  }, [paintLinkColor]);

  const focusInitialNode = useCallback(() => {
    if (initialCameraApplied.current || !graphData.nodes.length || !fgRef.current) return;
    const degree = new Map<string, number>();
    for (const link of graphData.links) {
      const source = idOf(link.source);
      const target = idOf(link.target);
      degree.set(source, (degree.get(source) || 0) + 1);
      degree.set(target, (degree.get(target) || 0) + 1);
    }
    const priority: Record<string, number> = { person: 2, group: 1, event: 1, media: 0 };
    const focus = [...graphData.nodes]
      .filter((node) => typeof node.x === 'number' && typeof node.y === 'number')
      .sort((left, right) =>
        ((degree.get(right.id) || 0) + (priority[right.kind] || 0))
        - ((degree.get(left.id) || 0) + (priority[left.kind] || 0)),
      )[0];
    if (!focus) return;
    initialCameraApplied.current = true;
    fgRef.current.centerAt(focus.x, focus.y, 0);
    fgRef.current.zoom(focus.kind === 'media' ? 1.9 : 1.65, 500);
  }, [graphData.links, graphData.nodes]);

  const tryFocusInitialNode = useCallback(() => {
    if (initialCameraApplied.current) return;
    initialCameraTicks.current += 1;
    // Wait until D3 has seeded coordinates, then establish a readable camera.
    if (initialCameraTicks.current < 18) return;
    focusInitialNode();
  }, [focusInitialNode]);

  const onNodeDragEnd = (node: GraphNode) => {
    node.fx = node.x;
    node.fy = node.y;
    if (typeof node.x === 'number' && typeof node.y === 'number') {
      savedPositions.current.set(node.id, { x: node.x, y: node.y });
    }
  };

  const stats = network.stats || {};
  const built = Number(buildStatus.processed || 0) > 0 || Number(stats.groups || 0) > 0;
  const canResume = ['stopped', 'interrupted', 'error'].includes(buildStatus.status);
  const progress = Math.max(0, Math.min(100, Number(buildStatus.percent || 0)));

  return (
    <div className="knowledge-graph-page">
      <section className="kg-heading">
        <div className="kg-heading-copy">
          <div className="kg-eyebrow"><Network size={13}/> KNOWLEDGE GRAPH · KÙZU + D3</div>
          <h2>Граф знаний</h2>
          <p>Интерактивная карта людей, событий, мест и смысловых связей твоей медиатеки.</p>
          <div className="kg-metrics">
            <span><b>{Number(stats.media || 0).toLocaleString('ru-RU')}</b> файлов</span>
            <span><b>{Number(stats.groups || 0).toLocaleString('ru-RU')}</b> групп</span>
            <span><b>{Number(stats.events || 0).toLocaleString('ru-RU')}</b> событий</span>
            <span><b>{Number(stats.links || 0).toLocaleString('ru-RU')}</b> связей</span>
          </div>
        </div>
        <div className="kg-heading-actions">
          {buildStatus.active
            ? <button className="subtle-btn danger-btn" onClick={stopBuild} disabled={busy}><Square size={14}/> Остановить AI</button>
            : canResume
              ? <button className="primary-btn" onClick={() => runBuild({ resume: true })} disabled={busy}><Play size={14}/> Продолжить AI</button>
              : !built
                ? <button className="primary-btn" onClick={() => runBuild({})} disabled={busy}><Sparkles size={14}/> Построить AI-граф</button>
                : <button className="primary-btn" onClick={() => runBuild({ incremental: true })} disabled={busy}><Sparkles size={14}/> Добавить файлы</button>}
          <button className="subtle-btn" onClick={() => cleanup(true)} disabled={busy || buildStatus.active}><Database size={14}/> Старый граф</button>
          <button className="subtle-btn" onClick={() => cleanup(false)} disabled={busy || buildStatus.active}><Database size={14}/> Очистить</button>
        </div>
      </section>

      {(buildStatus.active || ['stopped', 'interrupted', 'error'].includes(buildStatus.status)) && (
        <section className="kg-build-status">
          <div className="kg-build-top">
            <b>{buildStatus.active ? 'AI строит иерархию' : buildStatus.status === 'error' ? 'Ошибка построения' : 'Построение приостановлено'}</b>
            <span>{buildStatus.processed || 0} / {buildStatus.total || 0} · {progress}%</span>
          </div>
          <div className="kg-progress"><i style={{ width: `${progress}%` }}/></div>
          <small>Каталогов: {buildStatus.catalogs_processed || 0} / {buildStatus.catalogs_total || 0} · Модель: {buildStatus.model || '—'}</small>
          {buildStatus.error && <small className="kg-error">{buildStatus.error}</small>}
        </section>
      )}
      {message && <div className="kg-message">{message}</div>}

      <section className="kg-controls">
        <label className="kg-search">
          <Search size={16}/>
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Найти файл, человека, тег или событие…"/>
          {search && <button type="button" onClick={() => setSearch('')} aria-label="Очистить поиск"><X size={14}/></button>}
          {filteredSuggestions.length > 0 && (
            <div className="kg-suggestions">
              {filteredSuggestions.map((node) => (
                <button type="button" key={node.id} onClick={() => focusNode(node)}>
                  <span className={`kg-suggestion-dot ${node.kind}`}/>
                  <span><b>{node.label}</b><small>{node.kind === 'media' ? node.path : node.kind}</small></span>
                  <ChevronRight size={14}/>
                </button>
              ))}
            </div>
          )}
        </label>
        <label className="kg-catalog-select">
          <FolderOpen size={15}/>
          <select value={catalogPath} onChange={(event) => { setCatalogPath(event.target.value); setSelected(null); }}>
            <option value="">Вся библиотека</option>
            {(network.catalogs || []).map((catalog) => <option key={catalog.path} value={catalog.path}>{catalog.name}</option>)}
          </select>
        </label>
        <button className="kg-tool-button" onClick={() => loadGraph()} disabled={loading} title="Обновить граф"><RefreshCw size={15} className={loading ? 'kg-spin' : ''}/></button>
        <button className="kg-tool-button" onClick={() => fgRef.current?.zoomToFit(650, 70)} title="Показать весь граф"><Maximize2 size={15}/></button>
      </section>

      <section className="kg-layer-panel">
        <div className="kg-layer-label"><SlidersHorizontal size={14}/> Слои графа</div>
        <div className="kg-layer-toggles">
          {LAYERS.map(({ key, label, icon: Icon }) => (
            <button type="button" key={key} className={layers[key] ? 'active' : ''} aria-pressed={layers[key]} onClick={() => toggleLayer(key)}>
              <Icon size={13}/>{label}
            </button>
          ))}
        </div>
        <label className="kg-single-face-filter">
          <input
            type="checkbox"
            checked={includeSingleFaces}
            onChange={(event) => setIncludeSingleFaces(event.target.checked)}
          />
          <span>Одиночные лица</span>
        </label>
        <div className="kg-ranges">
          <label><span>Глубина связей <b>{depth}</b></span><input type="range" min="1" max="4" step="1" value={depth} onChange={(event) => setDepth(Number(event.target.value))}/></label>
          <label><span>Лимит файлов <b>{limit.toLocaleString('ru-RU')}</b></span><input type="range" min="100" max="1500" step="50" value={limit} onChange={(event) => setLimit(Number(event.target.value))}/></label>
        </div>
      </section>

      <section className="kg-graph-shell">
        <div className="kg-graph-topline">
          <span><i/> ФИЗИЧЕСКАЯ СИМУЛЯЦИЯ <b>{network.nodes?.length || 0}</b> узлов · <b>{network.links?.length || 0}</b> рёбер</span>
          <span>{network.truncated ? `Показан срез из ${limit} файлов` : 'Все найденные связи в выбранной области'}</span>
        </div>
        <div ref={canvasRef} className="kg-canvas" style={{ height: canvasHeight }}>
          {network.nodes.length > 0 && (
            <ForceGraphCanvas
              ref={fgRef}
              graphData={graphData}
              width={canvasWidth}
              height={canvasHeight}
              backgroundColor="#080d17"
              nodeId="id"
              nodeRelSize={5}
              nodeVal={(node: GraphNode) => Number(node.size_value || 7)}
              nodeCanvasObject={paintNode}
              nodeCanvasObjectMode={() => 'replace'}
              linkSource="source"
              linkTarget="target"
              linkWidth={(link: GraphLink) => Math.max(0.35, Number(link.weight || 0.2) * (link.kind === 'similar' ? 1.15 : 1.7))}
              linkColor={paintLinkColor}
              linkCanvasObject={paintLink}
              linkCanvasObjectMode={() => 'replace'}
              linkLabel={(link: GraphLink) => link.label || link.kind}
              linkDirectionalParticles={(link: GraphLink) => hovered && neighbors.edgeIds.has(link.id) ? 2 : 0}
              linkDirectionalParticleWidth={1.6}
              linkDirectionalParticleSpeed={0.004}
              cooldownTicks={220}
              cooldownTime={1800}
              d3AlphaDecay={0.025}
              d3VelocityDecay={0.32}
              enableNodeDrag
              enableZoomInteraction
              enablePanInteraction
              enablePointerInteraction
              minZoom={0.18}
              maxZoom={12}
              onEngineTick={tryFocusInitialNode}
              onNodeHover={(node: any) => setHovered(node || null)}
              onNodeClick={(node: any) => setSelected(node)}
              onNodeDragEnd={(node: any) => onNodeDragEnd(node)}
              onEngineStop={focusInitialNode}
            />
          )}
          {loading && <div className="kg-loading"><span className="kg-loader"/> Обновляю данные графа…</div>}
          {graphError && <div className="kg-canvas-error">{graphError}<button onClick={loadGraph}>Повторить</button></div>}
          {!loading && !graphError && network.nodes.length === 0 && (
            <div className="kg-empty">
              <div><Network size={25}/></div>
              <b>Пока нечего визуализировать</b>
              <span>Проверь каталоги или запусти построение AI-графа после анализа медиа.</span>
            </div>
          )}
          <div className="kg-canvas-controls">
            <button onClick={() => fgRef.current?.zoom((fgRef.current?.zoom() || 1) * 1.25, 180)} title="Приблизить"><ZoomIn size={15}/></button>
            <button onClick={() => fgRef.current?.zoomToFit(600, 70)} title="Вписать граф"><Maximize2 size={15}/></button>
          </div>

          {selected && (
            <aside className="kg-drawer">
              <div className="kg-drawer-head">
                <div><small>{selected.kind === 'media' ? 'МЕДИАФАЙЛ' : selected.kind.toUpperCase()}</small><b>{selected.label}</b></div>
                <button onClick={() => setSelected(null)} aria-label="Закрыть панель"><X size={17}/></button>
              </div>
              <div className="kg-drawer-body">
                {selected.kind === 'media' && (
                  <div className="kg-drawer-preview">
                    {selected.media_type === 'audio'
                      ? <div className="kg-audio-preview"><ImageIcon size={24}/><button type="button" onClick={() => window.dispatchEvent(new CustomEvent('rosh:open-media', { detail: { id: selected.media_id || Number(String(selected.id).match(/\d+$/)?.[0] || 0) } }))}>Открыть аудио в просмотрщике</button></div>
                      : <button type="button" className="kg-drawer-preview-open" onClick={() => window.dispatchEvent(new CustomEvent('rosh:open-media', { detail: { id: selected.media_id || Number(String(selected.id).match(/\d+$/)?.[0] || 0) } }))}>
                          {selected.thumbnail_url ? <img src={selected.thumbnail_url} alt={selected.label}/> : <ImageIcon size={28}/>}
                          {selected.media_type === 'video' && <span>Открыть видео</span>}
                        </button>}
                  </div>
                )}
                {selected.description && <p className="kg-drawer-description">{selected.description}</p>}
                {selected.path && <div className="kg-detail-row"><span>Путь</span><b title={selected.path}>{selected.path}</b></div>}
                {selected.taken_at && <div className="kg-detail-row"><span>Дата</span><b>{new Date(selected.taken_at).toLocaleString('ru-RU')}</b></div>}
                {selected.kind === 'media' && (selected.tags || []).length > 0 && (
                  <div className="kg-tag-cloud">{(selected.tags || []).map((tag: string) => <span key={tag}>{tag}</span>)}</div>
                )}
                {selected.kind === 'media' && (selected.objects || []).length > 0 && (
                  <div className="kg-tag-cloud kg-entity-cloud">{(selected.objects || []).map((item: string) => <span key={item}>{item}</span>)}</div>
                )}
                <div className="kg-related-title">Связанные узлы <span>{selectedNeighbors.length}</span></div>
                {selectedNeighbors.length === 0
                  ? <div className="kg-no-related">В текущем срезе нет загруженных соседей.</div>
                  : <div className="kg-related-list">
                    {selectedNeighbors.map(({ node, relation, weight }) => (
                      <button key={node.id} onClick={() => focusNode(node)}>
                        <span className={`kg-related-dot ${node.kind}`}/>
                        <span><b>{node.label}</b><small>{relation} · вес {Number(weight).toFixed(2)}</small></span>
                        <ChevronRight size={14}/>
                      </button>
                    ))}
                  </div>}
              </div>
            </aside>
          )}
          <div className="kg-legend">
            {[
              ['media', 'Медиа'], ['group', 'Группы'], ['event', 'События'],
              ['tag', 'Теги'], ['person', 'Люди'], ['location', 'Места'], ['entity', 'Объекты'],
            ].map(([kind, label]) => <span key={kind}><i style={{ background: COLORS[kind] }}/>{label}</span>)}
          </div>
        </div>
      </section>
      <div className="kg-footnote">
        <span>Перетаскивай узлы, колесо мыши — масштаб, наведение — цепочка связей, клик — подробности.</span>
        <span>{network.stats?.similar_links || 0} смысловых связей</span>
      </div>
    </div>
  );
}
