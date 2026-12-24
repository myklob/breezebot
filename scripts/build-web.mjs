#!/usr/bin/env node
// Build the static web app for hosting (Cloudflare Pages, or the API
// Worker's static assets).
//
//   node scripts/build-web.mjs                       -> dist/web, same-origin API
//   BREEZEBOT_API_URL=https://api.example.com \
//     node scripts/build-web.mjs                     -> dist/web, API elsewhere
//
// There is no bundling step: the app is plain ES modules. This copies
// src/nightcool/web/static and writes config.js, the one file that differs
// between deployments. (The Python server generates config.js itself.)
import { cpSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(root, "src/nightcool/web/static");
const out = resolve(root, process.argv[2] ?? "dist/web");
const apiUrl = (process.env.BREEZEBOT_API_URL ?? "").replace(/\/+$/, "");

if (apiUrl && !/^https?:\/\//.test(apiUrl)) {
  console.error(`BREEZEBOT_API_URL must start with http:// or https:// (got "${apiUrl}")`);
  process.exit(1);
}

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });
cpSync(source, out, { recursive: true });
writeFileSync(
  resolve(out, "config.js"),
  `// Written by scripts/build-web.mjs.\nwindow.BREEZEBOT_API_URL = ${JSON.stringify(apiUrl)};\n`,
);
console.log(`Built ${out} (API: ${apiUrl || "same origin"})`);
