import type { NextConfig } from "next";

const apiOrigin = process.env.VENTUREOS_API_ORIGIN ?? "http://127.0.0.1:8001";
const config: NextConfig = {
  agentRules: false,
  experimental: { agentUpgrade: false },
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${apiOrigin}/:path*` }];
  },
};

export default config;
