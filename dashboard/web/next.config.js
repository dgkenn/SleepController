/** @type {import('next').NextConfig} */
const nextConfig = {
  // The proxy to the API waits up to 10 min: the Apple Health export upload (/import) can be
  // hundreds of MB from a phone (the 30 s default would cut it off).
  experimental: { proxyTimeout: 600000 },
  async rewrites() {
    const apiUrl = process.env.API_URL || 'http://localhost:8000';
    // Strip the /api prefix so requests reach the FastAPI routes mounted at root
    // (e.g. /api/auth/login -> {apiUrl}/auth/login). This mirrors Caddy's
    // `handle_path /api/*` behaviour so standalone `next start` works identically.
    return [
      {
        source: '/api/:path*',
        destination: `${apiUrl}/:path*`,
      },
    ];
  },
};

module.exports = nextConfig;
