import type { NextConfig } from "next";
const api = process.env.MODELGUARD_API_URL || "http://api:8000";
const nextConfig: NextConfig = { async rewrites() { return [{ source: "/backend/:path*", destination: api + "/:path*" }]; } };
export default nextConfig;