import path from "node:path";
import type { NextConfig } from "next";

// The repo root, so the app can import design/tokens.css as-is (DESIGN-BRIEF).
const repoRoot = path.join(__dirname, "..");

const nextConfig: NextConfig = {
  // Public URL layout (DEPLOY.md): the app lives only under /delphisvision.
  basePath: "/delphisvision",
  turbopack: { root: repoRoot },
  outputFileTracingRoot: repoRoot,
};

export default nextConfig;
