/**
 * The BreezeBot API Worker: the hosted backend behind the REST contract in
 * docs/API.md. It can also serve the web app itself (see `assets` in
 * wrangler.jsonc), in which case everything is one origin and no CORS is
 * involved.
 */
import type { Env } from "../../lib/env";
import { handleRequest } from "./router";

export default {
  fetch(request: Request, env: Env): Promise<Response> {
    return handleRequest(request, env);
  },
} satisfies ExportedHandler<Env>;
