import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backend = 'http://127.0.0.1:8797'

export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    proxy: { '/api': backend, '/mcp': backend, '/health': backend },
  },
  build: { outDir: 'dist', emptyOutDir: true, sourcemap: false },
})
