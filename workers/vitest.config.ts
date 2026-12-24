import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

const here = dirname(fileURLToPath(import.meta.url));

export default defineConfig(async () => {
  const migrations = await readD1Migrations(resolve(here, "migrations"));
  return {
    test: {
      projects: [
        {
          test: { name: "engine", environment: "node", include: ["engine/**/*.test.ts"] },
        },
        {
          plugins: [
            cloudflareTest({
              main: "./api/src/index.ts",
              miniflare: {
                compatibilityDate: "2026-06-01",
                compatibilityFlags: ["nodejs_compat"],
                d1Databases: ["DB"],
                kvNamespaces: ["CACHE"],
                bindings: { TEST_MIGRATIONS: migrations },
              },
            }),
          ],
          test: { name: "workers", include: ["test/**/*.test.ts"], setupFiles: ["./test/setup.ts"] },
        },
      ],
    },
  };
});
