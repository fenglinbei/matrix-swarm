import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api/ws': {
        target: 'http://127.0.0.1:18770',
        ws: true,
        changeOrigin: true,
      },
      '/api': {
        target: 'http://127.0.0.1:18770',
        changeOrigin: true,
      },
      '/ingest': {
        target: 'http://127.0.0.1:18770',
        changeOrigin: true,
      },
      '/healthz': {
        target: 'http://127.0.0.1:18770',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
});
