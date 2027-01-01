// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useEffect, useState } from 'react';
import { api, getAccessToken } from './api';

interface AuthenticatedMediaSource {
  url: string | null;
  loading: boolean;
  error: string | null;
  progress: number | null;
  retry: () => void;
}

/**
 * Native media elements cannot attach GraphSieve's Bearer token to their
 * requests. Resolve same-origin protected media to an object URL first.
 */
export function useAuthenticatedMediaSource(src: string): AuthenticatedMediaSource {
  const [url, setUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  useEffect(() => {
    if (!src) {
      setUrl(null);
      setLoading(false);
      setError('Не указан источник медиа.');
      return;
    }
    if (/^(blob:|data:)/i.test(src)) {
      setUrl(src);
      setLoading(false);
      setError(null);
      setProgress(100);
      return;
    }

    let target: URL;
    try {
      target = new URL(src, window.location.href);
    } catch {
      setUrl(null);
      setLoading(false);
      setError('Некорректный адрес медиафайла.');
      return;
    }
    if (target.origin !== window.location.origin) {
      setUrl(src);
      setLoading(false);
      setError(null);
      setProgress(100);
      return;
    }

    const controller = new AbortController();
    let objectUrl: string | null = null;
    let active = true;
    setUrl(null);
    setLoading(true);
    setError(null);
    setProgress(0);

    const load = async () => {
      try {
        let token = getAccessToken();
        const request = () => fetch(target.toString(), {
          credentials: 'include',
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          signal: controller.signal,
          cache: 'no-store',
        });
        let response = await request();
        if (response.status === 401) {
          token = await api.authRefresh();
          if (token) response = await request();
        }
        if (!response.ok) {
          throw new Error(response.status === 404
            ? 'Медиафайл недоступен или заблокирован.'
            : response.status === 410
              ? 'Исходный файл больше не доступен на диске.'
              : `Не удалось загрузить медиафайл (HTTP ${response.status}).`);
        }

        const totalHeader = response.headers.get('content-length');
        const total = totalHeader ? Number(totalHeader) : 0;
        const reader = response.body?.getReader();
        let blob: Blob;
        if (reader) {
          const chunks: Uint8Array[] = [];
          let loaded = 0;
          while (true) {
            const result = await reader.read();
            if (result.done) break;
            if (result.value) {
              chunks.push(result.value);
              loaded += result.value.byteLength;
              if (active && total > 0) setProgress(Math.min(99, Math.round(loaded / total * 100)));
            }
          }
          const parts: BlobPart[] = chunks.map((chunk) =>
            chunk.buffer.slice(chunk.byteOffset, chunk.byteOffset + chunk.byteLength) as ArrayBuffer,
          );
          blob = new Blob(parts, { type: response.headers.get('content-type') || 'application/octet-stream' });
        } else {
          blob = await response.blob();
        }
        if (!active) return;
        objectUrl = URL.createObjectURL(blob);
        setUrl(objectUrl);
        setProgress(100);
        setLoading(false);
      } catch (reason) {
        if (!active || (reason instanceof DOMException && reason.name === 'AbortError')) return;
        setUrl(null);
        setLoading(false);
        setError(reason instanceof Error ? reason.message : 'Не удалось загрузить медиафайл.');
      }
    };
    void load();

    return () => {
      active = false;
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [src, attempt]);

  return { url, loading, error, progress, retry };
}
