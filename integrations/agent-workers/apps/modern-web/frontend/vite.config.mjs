export default {
  cacheDir: '/tmp/modern-web-cache',
  server: {
    host: '0.0.0.0',
    port: 5173,
    strictPort: true,
    allowedHosts: ['app.test', 'app'],
    proxy: {
      '/api': 'http://backend:8000',
      '/openapi.json': 'http://backend:8000'
    }
  }
};
