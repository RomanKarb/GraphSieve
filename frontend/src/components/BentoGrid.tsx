// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useMemo, useRef, useState, type CSSProperties, type Key, type ReactNode } from 'react';

export type BentoFaceRegion = {
  x: number;
  y: number;
  width: number;
  height: number;
  score?: number;
};

export type BentoMediaItem = {
  id?: number | string;
  width?: number | null;
  height?: number | null;
  visual_width?: number | null;
  visual_height?: number | null;
  /** Container/display-matrix rotation reported by ffprobe for video streams. */
  rotation?: number | string | null;
  rotation_degrees?: number | string | null;
  rotate?: number | string | null;
  video_rotation?: number | string | null;
  display_rotation?: number | string | null;
  media_type?: string;
  face_count?: number | null;
  face_regions?: BentoFaceRegion[] | null;
  is_favorite?: boolean;
  [key: string]: any;
};

export type BentoSpan = {
  columnSpan: number;
  rowSpan: number;
};

export type BentoPlacement<T> = BentoSpan & {
  item: T;
  index: number;
  column: number;
  row: number;
};

type PendingItem<T> = {
  item: T;
  index: number;
  span: BentoSpan;
};

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function getVisualDimensions(item: BentoMediaItem): { width: number; height: number } {
  const visualWidth = Number(item.visual_width);
  const visualHeight = Number(item.visual_height);

  // visual_width/height are already display-oriented (including EXIF or stream
  // transforms), so never apply a second rotation to them.
  if (visualWidth > 0 && visualHeight > 0) {
    return { width: visualWidth, height: visualHeight };
  }

  let width = Number(item.width) || 0;
  let height = Number(item.height) || 0;

  // ffprobe commonly reports the encoded frame dimensions (e.g. 1920×1080)
  // while a 90°/270° display matrix tells players to show it as portrait.
  // The Bento packer must use the displayed orientation, not the coded one.
  if (item.media_type === 'video' && width > 0 && height > 0) {
    const rawRotation =
      item.rotation ?? item.rotation_degrees ?? item.video_rotation ??
      item.display_rotation ?? item.rotate;
    const parsedRotation = typeof rawRotation === 'string'
      ? Number.parseFloat(rawRotation.replace(/[^0-9+-.]/g, ''))
      : Number(rawRotation);
    if (Number.isFinite(parsedRotation)) {
      const angle = ((Math.round(parsedRotation) % 360) + 360) % 360;
      if (angle === 90 || angle === 270) [width, height] = [height, width];
    }
  }

  return { width, height };
}

/** Pick a square-cell footprint from EXIF-corrected, visually displayed dimensions. */
export function getPreferredBentoSpan(item: BentoMediaItem, _index: number, _columns: number): BentoSpan {
  const { width, height } = getVisualDimensions(item);
  const ratio = width > 0 && height > 0 ? width / height : 1;

  if (item.media_type === 'audio' || width <= 0 || height <= 0) {
    return { columnSpan: 1, rowSpan: 1 };
  }

  // Keep the visual rhythm compact: tiles may use only 1x1, 2x1 or 1x2 cells.
  if (ratio > 1.2) return { columnSpan: 2, rowSpan: 1 };
  if (ratio < 0.82) return { columnSpan: 1, rowSpan: 2 };
  return { columnSpan: 1, rowSpan: 1 };
}

function isFree(occupied: boolean[][], row: number, column: number): boolean {
  return !occupied[row]?.[column];
}

function canPlace(
  occupied: boolean[][],
  row: number,
  column: number,
  span: BentoSpan,
  columns: number,
): boolean {
  if (column < 0 || column + span.columnSpan > columns) return false;
  for (let y = row; y < row + span.rowSpan; y += 1) {
    for (let x = column; x < column + span.columnSpan; x += 1) {
      if (!isFree(occupied, y, x)) return false;
    }
  }
  return true;
}

function markRect(occupied: boolean[][], row: number, column: number, span: BentoSpan, value: boolean): void {
  for (let y = row; y < row + span.rowSpan; y += 1) {
    if (!occupied[y]) occupied[y] = [];
    for (let x = column; x < column + span.columnSpan; x += 1) occupied[y][x] = value;
  }
}

function tileAspectPenalty<T extends BentoMediaItem>(item: T, span: BentoSpan): number {
  const { width, height } = getVisualDimensions(item);
  if (width <= 0 || height <= 0) return 0;
  return Math.abs(Math.log((span.columnSpan / span.rowSpan) / (width / height)));
}

function closeBottomEdge<T extends BentoMediaItem>(
  placements: BentoPlacement<T>[],
  occupied: boolean[][],
  columns: number,
): void {
  // Avoid stretching a one/two-item day; larger groups get one-cell edge tuning.
  if (placements.length < columns - 1) return;

  let bottomRow = 0;
  for (const placement of placements) bottomRow = Math.max(bottomRow, placement.row + placement.rowSpan - 1);

  const expanded = new Set<BentoPlacement<T>>();
  for (let column = 0; column < columns; column += 1) {
    if (!isFree(occupied, bottomRow, column)) continue;

    const candidates: Array<{ placement: BentoPlacement<T>; direction: 'left' | 'right'; score: number }> = [];
    for (const placement of placements) {
      if (expanded.has(placement)) continue;
      if (bottomRow < placement.row || bottomRow >= placement.row + placement.rowSpan) continue;

      // Only a square 1x1 item can grow, and only to a 2x1 landscape tile.
      if (placement.columnSpan >= 2 || placement.rowSpan >= 2) continue;
      const { width: sourceWidth, height: sourceHeight } = getVisualDimensions(placement.item);
      const sourceRatio = sourceWidth > 0 && sourceHeight > 0 ? sourceWidth / sourceHeight : 1;
      const expandedRatio = (placement.columnSpan + 1) / placement.rowSpan;
      // Do not widen portrait, square, or narrow-document cards just to fill an edge.
      if (sourceRatio < 1.25 && expandedRatio > sourceRatio * 1.35) continue;

      let direction: 'left' | 'right' | null = null;
      const rightEdge = placement.column + placement.columnSpan;
      if (rightEdge === column) direction = 'right';
      else if (placement.column === column + 1) direction = 'left';
      if (!direction) continue;

      const targetColumn = direction === 'right' ? rightEdge : placement.column - 1;
      if (targetColumn < 0 || targetColumn >= columns || placement.columnSpan >= columns) continue;

      let clear = true;
      for (let row = placement.row; row < placement.row + placement.rowSpan; row += 1) {
        if (!isFree(occupied, row, targetColumn)) {
          clear = false;
          break;
        }
      }
      if (!clear) continue;

      const expandedSpan = { columnSpan: placement.columnSpan + 1, rowSpan: placement.rowSpan };
      candidates.push({ placement, direction, score: tileAspectPenalty(placement.item, expandedSpan) });
    }

    candidates.sort((a, b) => a.score - b.score);
    const chosen = candidates[0];
    if (!chosen) continue;

    if (chosen.direction === 'left') chosen.placement.column -= 1;
    chosen.placement.columnSpan += 1;
    markRect(occupied, chosen.placement.row, chosen.placement.column, chosen.placement, true);
    expanded.add(chosen.placement);
  }
}

/**
 * Deterministic row-major rectangle packer. It checks a bounded lookahead window
 * before placing each item, then tunes the bottom edge without overlapping cards.
 */
export function packBentoItems<T extends BentoMediaItem>(
  items: readonly T[],
  columns: number,
): BentoPlacement<T>[] {
  const columnCount = clamp(Math.floor(columns || 5), 3, 5);
  const occupied: boolean[][] = [];
  const placements: BentoPlacement<T>[] = [];
  const pending: PendingItem<T>[] = [];
  let sourceIndex = 0;
  let scanRow = 0;
  let scanColumn = 0;

  const refillLookahead = () => {
    while (pending.length < 12 && sourceIndex < items.length) {
      const item = items[sourceIndex];
      pending.push({ item, index: sourceIndex, span: getPreferredBentoSpan(item, sourceIndex, columnCount) });
      sourceIndex += 1;
    }
  };

  const nextFreeCell = () => {
    while (!isFree(occupied, scanRow, scanColumn)) {
      scanColumn += 1;
      if (scanColumn >= columnCount) {
        scanColumn = 0;
        scanRow += 1;
      }
    }
    return { row: scanRow, column: scanColumn };
  };

  while (pending.length > 0 || sourceIndex < items.length) {
    refillLookahead();
    const cell = nextFreeCell();
    const remaining = columnCount - cell.column;
    let chosenIndex = -1;
    let chosenScore = Number.POSITIVE_INFINITY;

    for (let offset = 0; offset < pending.length; offset += 1) {
      const candidate = pending[offset];
      if (candidate.span.columnSpan > remaining) continue;
      if (!canPlace(occupied, cell.row, cell.column, candidate.span, columnCount)) continue;

      const unused = remaining - candidate.span.columnSpan;
      const score =
        unused * 8 +
        (unused === 1 ? 12 : 0) +
        offset * 0.28 +
        tileAspectPenalty(candidate.item, candidate.span) * 0.16 -
        (unused === 0 ? 2 : 0);
      if (score < chosenScore) {
        chosenScore = score;
        chosenIndex = offset;
      }
    }

    if (chosenIndex < 0) {
      chosenIndex = 0;
      const original = pending[0];
      const fallback: BentoSpan = {
        columnSpan: Math.max(1, Math.min(original.span.columnSpan, remaining)),
        rowSpan: original.span.rowSpan,
      };
      while (fallback.rowSpan > 1 && !canPlace(occupied, cell.row, cell.column, fallback, columnCount)) {
        fallback.rowSpan -= 1;
      }
      while (fallback.columnSpan > 1 && !canPlace(occupied, cell.row, cell.column, fallback, columnCount)) {
        fallback.columnSpan -= 1;
      }
      if (!canPlace(occupied, cell.row, cell.column, fallback, columnCount)) {
        fallback.columnSpan = 1;
        fallback.rowSpan = 1;
      }
      original.span = fallback;
    }

    const selected = pending.splice(chosenIndex, 1)[0];
    const placement: BentoPlacement<T> = {
      item: selected.item,
      index: selected.index,
      row: cell.row,
      column: cell.column,
      columnSpan: selected.span.columnSpan,
      rowSpan: selected.span.rowSpan,
    };
    placements.push(placement);
    markRect(occupied, placement.row, placement.column, placement, true);
  }

  // Keep the requested tile footprint; do not expand cards to fill the bottom edge.
  return placements;
}

export function estimateBentoRows(items: readonly BentoMediaItem[], columns: number): number {
  const columnCount = clamp(Math.floor(columns || 5), 3, 5);
  let area = 0;
  let tallest = 1;
  items.forEach((item, index) => {
    const span = getPreferredBentoSpan(item, index, columnCount);
    area += span.columnSpan * span.rowSpan;
    tallest = Math.max(tallest, span.rowSpan);
  });
  return Math.max(1, tallest, Math.ceil(area / (columnCount * 0.82)));
}

/** Face-aware focus for mild object-cover cropping. Face boxes are source-pixel coordinates. */
export function getBentoObjectPosition(item: BentoMediaItem): string {
  const regions = Array.isArray(item.face_regions) ? item.face_regions : [];
  const { width: imageWidth, height: imageHeight } = getVisualDimensions(item);
  if (!regions.length || imageWidth <= 0 || imageHeight <= 0) return '50% 50%';

  let totalWeight = 0;
  let centerX = 0;
  let centerY = 0;

  for (const region of regions) {
    const x = Number(region.x);
    const y = Number(region.y);
    const width = Number(region.width);
    const height = Number(region.height);
    if (![x, y, width, height].every(Number.isFinite) || width <= 0 || height <= 0) continue;

    const normalized = Math.max(Math.abs(x), Math.abs(y), Math.abs(width), Math.abs(height)) <= 1;
    const left = normalized ? x : x / imageWidth;
    const top = normalized ? y : y / imageHeight;
    const regionWidth = normalized ? width : width / imageWidth;
    const regionHeight = normalized ? height : height / imageHeight;
    const areaWeight = Math.sqrt(Math.max(0.0001, regionWidth * regionHeight));
    const confidence = clamp(Number(region.score) || 0.5, 0.05, 1);
    const weight = areaWeight * confidence;

    centerX += clamp(left + regionWidth / 2, 0, 1) * weight;
    centerY += clamp(top + regionHeight / 2, 0, 1) * weight;
    totalWeight += weight;
  }

  if (totalWeight <= 0) return '50% 50%';
  return (
    String(Math.round(clamp(centerX / totalWeight, 0, 1) * 1000) / 10) +
    '% ' +
    String(Math.round(clamp(centerY / totalWeight, 0, 1) * 1000) / 10) +
    '%'
  );
}

export function columnsForViewport(width: number): number {
  if (width < 640) return 3;
  if (width < 1024) return 4;
  return 5;
}

export type BentoGridProps<T extends BentoMediaItem> = {
  items: readonly T[];
  renderItem: (item: T, index: number) => ReactNode;
  getKey?: (item: T, index: number) => Key;
  className?: string;
  gap?: number;
};

export function BentoGrid<T extends BentoMediaItem>({
  items,
  renderItem,
  getKey,
  className = '',
  gap = 6,
}: BentoGridProps<T>) {
  const host = useRef<HTMLDivElement | null>(null);
  const [metrics, setMetrics] = useState({ columns: 5, cellSize: 160 });

  useEffect(() => {
    const node = host.current;
    if (!node) return;

    const measure = () => {
      const width = node.clientWidth;
      const columns = columnsForViewport(window.innerWidth);
      const cellSize = Math.max(1, (width - gap * (columns - 1)) / columns);
      setMetrics((current) => {
        if (current.columns === columns && Math.abs(current.cellSize - cellSize) < 0.5) return current;
        return { columns, cellSize };
      });
    };

    measure();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null;
    observer?.observe(node);
    window.addEventListener('resize', measure);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [gap]);

  const placements = useMemo(() => packBentoItems(items, metrics.columns), [items, metrics.columns]);
  const gridStyle = {
    '--bento-columns': String(metrics.columns),
    '--bento-cell-size': String(metrics.cellSize) + 'px',
    '--bento-gap': String(gap) + 'px',
  } as CSSProperties;

  return (
    <div ref={host} className={'bento-grid ' + className} style={gridStyle}>
      {placements.map((placement) => {
        const key = getKey ? getKey(placement.item, placement.index) : placement.item.id ?? placement.index;
        const itemStyle: CSSProperties = {
          gridColumn: String(placement.column + 1) + ' / span ' + String(placement.columnSpan),
          gridRow: String(placement.row + 1) + ' / span ' + String(placement.rowSpan),
        };
        return (
          <div className="bento-grid-item" key={key} style={itemStyle}>
            {renderItem(placement.item, placement.index)}
          </div>
        );
      })}
    </div>
  );
}
