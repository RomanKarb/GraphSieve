// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useState } from 'react';

interface AuthenticatedMediaSource {
  url: string | null;
  loading: false;
  error: string | null;
  progress: 100 | null;
  attempt: number;
  retry: () => void;
}

/**
 * Keep protected media on its original same-origin URL.
 *
 * The browser sends the GraphSieve HttpOnly session cookie automatically and
 * can use HTTP Range requests for immediate playback/seeking. Fetching the
 * entire file into a Blob first defeats streaming and delays playback until
 * every byte has downloaded.
 */
export function useAuthenticatedMediaSource(src: string): AuthenticatedMediaSource {
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);
  const value = String(src || '').trim();
  if (!value) {
    return { url: null, loading: false, error: 'Не указан источник медиа.', progress: null, attempt, retry };
  }
  try {
    const target = new URL(value, window.location.href);
    if (target.origin !== window.location.origin) {
      return { url: value, loading: false, error: null, progress: 100, attempt, retry };
    }
    // Same-origin requests include the HttpOnly authentication cookie. Keep
    // the URL intact so the browser's media stack can stream with byte ranges.
    return { url: target.href, loading: false, error: null, progress: 100, attempt, retry };
  } catch {
    return { url: null, loading: false, error: 'Некорректный адрес медиафайла.', progress: null, attempt, retry };
  }
}
