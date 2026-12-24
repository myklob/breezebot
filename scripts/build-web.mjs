#!/usr/bin/env node
// Build the static web app for hosting (Cloudflare Pages, or the API
// Worker's static assets).
//
//   node scripts/build-web.mjs                       -> dist/web, same-origin API
//   BREEZEBOT_API_URL=https://api.example.com \
//     node scripts/build-web.mjs                     -> dist/web, API elsewhere
//
// There is no bundling step: the app is plain ES modules. This copies
// src/nightcool/web/static, writes config.js, the one file that differs
// between deployments (the Python server generates its own), and adds a
// _headers file with the security headers the host should send.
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
// Read by Cloudflare, for both Pages and a Worker's static assets. The app
// has a sign-out and a delete-account button, so no other site may frame it.
writeFileSync(
  resolve(out, "_headers"),
  `/*
  X-Frame-Options: DENY
  X-Content-Type-Options: nosniff
  Referrer-Policy: strict-origin-when-cross-origin
`,
);
console.log(`Built ${out} (API: ${apiUrl || "same origin"})`);
