import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// The frontend never holds an API key: every call goes to the backend, which
// owns the credentials. In development Vite proxies /api to FastAPI so the two
// servers share an origin and no CORS or second env file is needed.
//
// Ports come from the one root .env, so changing BACKEND_PORT or FRONTEND_PORT
// there moves both halves of the app together.
const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, repoRoot, '')
  const backendPort = env.BACKEND_PORT || '8000'
  const frontendPort = Number(env.FRONTEND_PORT || 5173)

  return {
    plugins: [react()],
    server: {
      port: frontendPort,
      proxy: {
        '/api': {
          target: `http://127.0.0.1:${backendPort}`,
          changeOrigin: true
        }
      }
    },
    build: { outDir: 'dist', emptyOutDir: true }
  }
})
