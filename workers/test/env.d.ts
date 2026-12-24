// What `env` holds inside the Workers test runtime: the real bindings (a
// local D1 and KV), plus the migrations vitest.config.ts reads from disk.
import type { D1Migration } from "cloudflare:test";

import type { Env as AppEnv } from "../lib/env";

declare global {
  namespace Cloudflare {
    interface Env extends AppEnv {
      TEST_MIGRATIONS: D1Migration[];
    }
  }
}
