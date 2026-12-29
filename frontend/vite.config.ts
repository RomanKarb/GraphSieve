import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(() => {
  const apiTarget = process.env.ROSH_API_TARGET || 'http://127.0.0.1:8000';
  const allowedHosts = (process.env.ROSH_ALLOWED_HOSTS || 'localhost,127.0.0.1')
    .split(',').map((item) => item.trim()).filter(Boolean);
  return {
    plugins: [react()],
    server: {
      host: '127.0.0.1',
      port: Number(process.env.ROSH_CLIENT_PORT || 5173),
      strictPort: true,
      proxy: {
        '/api': { target: apiTarget, changeOrigin: false, xfwd: true },
        '/ws': { target: apiTarget, ws: true, changeOrigin: false, xfwd: true },
      },
    },
    preview: {
      host: process.env.ROSH_PREVIEW_HOST || '127.0.0.1',
      port: Number(process.env.ROSH_CLIENT_PORT || 5173),
      strictPort: true,
      allowedHosts,
      proxy: {
        '/api': { target: apiTarget, changeOrigin: false, xfwd: true },
        '/ws': { target: apiTarget, ws: true, changeOrigin: false, xfwd: true },
      },
      headers: {
        'X-Content-Type-Options': 'nosniff',
        'X-Frame-Options': 'DENY',
        'Referrer-Policy': 'strict-origin-when-cross-origin',
        'Cross-Origin-Resource-Policy': 'same-origin',
        'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' ws: wss:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
      },
    },
  };
});
