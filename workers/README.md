# The hosted backend

Two Cloudflare Workers that offer the same API as the self-hosted Python
server, so one web app runs against either. The contract is
[docs/API.md](../docs/API.md); going live is [docs/DEPLOY.md](../docs/DEPLOY.md).

```
engine/       the decision engine: a port of src/nightcool/engine.py
lib/          everything the two Workers share
api/          breezebot-api: routes, and serving the web app
cron/         breezebot-cron: polls households every 15 minutes
migrations/   the D1 schema
test/         tests that run inside the Workers runtime
```

## Running it locally

No Cloudflare account needed. From this directory:

```sh
npm install
echo 'DEV_MAGIC_LINKS="true"' > api/.dev.vars
node ../scripts/build-web.mjs
npm run migrate:local
npm run dev
```

Open <http://localhost:8787>, enter any email address, and follow the link the
app shows you in place of sending an email. That shortcut only works on
localhost, even if the setting is turned on in production by mistake.

`npm run dev` doesn't start the cron Worker. To run one poll against the same
local database:

```sh
npx wrangler dev --config cron/wrangler.jsonc --port 8788 \
  --persist-to api/.wrangler/state --test-scheduled
curl "http://localhost:8788/__scheduled?cron=*/15+*+*+*+*"
```

## Tests

```sh
npm test              # everything
npm run test:engine   # the engine only
npm run typecheck
```

## Changing the engine

The engine exists in Python and TypeScript, and the two have to give the same
answer, word for word. Both are tested against
`tests/fixtures/engine_corpus.json`, which the Python engine generates. To
change a rule:

1. Change `src/nightcool/engine.py` and `engine/engine.ts` together.
2. Add a scenario for it in `tests/corpus.py`.
3. Run `python -m tests.corpus --write` at the repository root.
4. Run both test suites.
