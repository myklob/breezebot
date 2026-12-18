import { defineConfig } from "vitest/config";

// The engine is plain TypeScript and runs in Node, where it can read the
// shared corpus from ../tests/fixtures. The Workers themselves are tested
// inside the Workers runtime; see vitest.workers.config.ts.
export default defineConfig({
  test: {
    name: "engine",
    environment: "node",
    include: ["engine/**/*.test.ts"],
  },
});
