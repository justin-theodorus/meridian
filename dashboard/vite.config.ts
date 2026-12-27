import path from 'node:path'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { '@': path.resolve(import.meta.dirname, './src') } },
  // The gateway's Content-Security-Policy allows no data: URLs.
  build: { assetsInlineLimit: 0 },
  server: {
    proxy: {
      '/v1': {
        target: process.env.MERIDIAN_GATEWAY_URL ?? 'http://127.0.0.1:8000',
        ws: true,
        // Keeps the browser's Host, which the gateway compares with the Origin.
        changeOrigin: false,
      },
    },
  },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
    restoreMocks: true,
    unstubGlobals: true,
  },
})
