# Deploying the hosted version

This is for running BreezeBot as a website that other people sign in to. To
run it for your own house you don't need any of this; see
[INSTALL.md](INSTALL.md).

The hosted version is two Cloudflare Workers sharing one database:

- **breezebot-api** serves the web app and the API.
- **breezebot-cron** runs every 15 minutes, checks each household's forecast
  and sends the notifications.

You need a Cloudflare account, Node 22.19 or newer, and a checkout of this
repository. Each sign-in method and notification channel needs its own setup,
and all of them are optional except that **you need at least one way to sign
in**: Google, Apple or email. The app only shows the ones you have set up.

> This setup has been run locally (`wrangler dev`, with the real weather
> service) but not yet on a live Cloudflare account. Go through
> [Check that it works](#check-that-it-works) before you share the address.

## 1. Create the database and the cache

```sh
cd workers
npm install
npx wrangler login
npx wrangler d1 create breezebot
npx wrangler kv namespace create breezebot-cache
```

The last two commands each print an id. Put them in place of `REPLACE_ME` in
**both** `workers/api/wrangler.jsonc` and `workers/cron/wrangler.jsonc`:
`database_id` for the database, `id` for the cache. They are not secret.

Then create the tables:

```sh
npm run migrate:remote
```

## 2. Set up signing in

Do at least one. The settings named here go under `vars` in
`workers/api/wrangler.jsonc`, except those marked as secrets.

`https://your-host` below is wherever the app will live: your own domain, or
the `workers.dev` address that the first deploy prints. If you don't know it
yet, do step 4 first and come back.

### Email links

Uses [Resend](https://resend.com). Sending needs a domain you own: add it on
Resend's **Domains** page and wait for it to verify.

| Setting | Value |
|---|---|
| `EMAIL_FROM` | `BreezeBot <hello@your-domain>` |
| `RESEND_API_KEY` (secret) | an API key from Resend |

The same two settings turn on email as a notification channel, so the cron
Worker needs them too.

### Google

1. In the Google Cloud Console, open **Clients** and choose **Create client**.
2. Application type: **Web application**.
3. Under **Authorized JavaScript origins**, add `https://your-host`, with no
   path. To try it locally, add both `http://localhost` and
   `http://localhost:8787`.
4. Put the client id in `GOOGLE_CLIENT_ID`. There is no secret to store: the
   Worker checks Google's signature on each sign-in.

### Apple

Needs a paid Apple Developer account.

1. Under **Identifiers**, have an App ID with Sign in with Apple enabled.
2. Create a **Services ID**, tick **Sign in with Apple**, choose
   **Configure**, and link it to that App ID.
3. Under **Website URLs**, add your host as the domain and
   `https://your-host/` as the return URL, with the trailing slash.
4. Put the Services ID in `APPLE_CLIENT_ID`.

People can hide their address from you when they sign in with Apple. To send
email to those addresses you also have to register your sending domain with
Apple, under Sign in with Apple for Email Communication.

## 3. Set up notifications

**ntfy** works with no setup. **Email** uses the Resend settings above.

**Browser push** needs a pair of keys. Make them once, and keep them:
changing them later disconnects every browser that has subscribed.

```sh
pip install -e .          # at the repository root, if you haven't already
nightcool web-push-keys
```

| Setting | Value |
|---|---|
| `VAPID_PUBLIC_KEY` | the public key it printed |
| `VAPID_PRIVATE_KEY` (secret) | the private key it printed |
| `VAPID_SUBJECT` | `mailto:` and an address where push services can reach you, or an `https://` page |

Put these, and `EMAIL_FROM`, in **both** `wrangler.jsonc` files. The API sends
the test notifications and the cron Worker sends the real ones.

**Air quality** works with no key, from Open-Meteo's model. For measured
values, set `AIRNOW_API_KEY` (free) or `PURPLEAIR_API_KEY`, both secrets, on
both Workers. AirNow is tried first.

### Storing the secrets

Never put a secret in `wrangler.jsonc`. This stores one on each Worker and
asks for the value:

```sh
npx wrangler secret put VAPID_PRIVATE_KEY --config api/wrangler.jsonc
npx wrangler secret put VAPID_PRIVATE_KEY --config cron/wrangler.jsonc
```

Do the same for `RESEND_API_KEY`, `AIRNOW_API_KEY` and `PURPLEAIR_API_KEY` if
you use them.

## 4. Deploy

```sh
node ../scripts/build-web.mjs     # writes the web app to dist/web
npm run deploy:api
npm run deploy:cron
```

`deploy:api` prints the address. To use your own domain, which has to be on
Cloudflare, add this to `workers/api/wrangler.jsonc` and deploy again:

```jsonc
"routes": [{ "pattern": "breezebot.example.com", "custom_domain": true }],
```

Change the host in your Google and Apple settings to match. Then turn on
**Always Use HTTPS** for the domain in the Cloudflare dashboard, under
**SSL/TLS → Edge Certificates**. Signing in only works over `https://`, and
without that setting someone who types the address without it can end up on a
page where it doesn't.

## Check that it works

1. `curl https://your-host/healthz` answers `{"ok":true,…}`.
2. `curl https://your-host/api/session` lists the sign-in methods you set up
   under `auth.methods`. If one is missing, its settings are incomplete.
3. Sign in with **each** method, finish setup with a real address, and send
   yourself a test notification from **Settings → Notifications**.
4. Watch a cron run. It logs one line every 15 minutes, like
   `poll run: 1 polled, 0 notified, 0 failed, …`:

   ```sh
   npx wrangler tail --config cron/wrangler.jsonc
   ```

5. Run a self-hosted copy for the same house for a week and compare the two
   histories. Both use the same rules, so they should agree apart from a few
   minutes of timing.

## How many households it can serve

Each run polls `CRON_BATCH_SIZE` households, longest wait first. The default
is 10, so **up to 10 households are checked every 15 minutes**. With 20, each
is checked every 30 minutes, and so on. Nothing fails; the advice just gets
less prompt.

These are the limits that matter on Cloudflare's free plan, as of December
2026:

| Limit | Free plan | What uses it |
|---|---|---|
| Outbound requests per run | 50 | 1 to 3 per household, plus notifications. A run stops early at `CRON_MAX_SUBREQUESTS`. |
| CPU time per run | 10 ms | Mostly reading new forecasts. Waiting for replies doesn't count. |
| Cache writes per day | 1,000 | 96 per neighbourhood for forecasts, up to 168 with air quality and gusts switched on. So six to ten neighbourhoods. Past that it still works but fetches more. |

**CPU time is the one to watch**, because it can't be known without a real
deployment. If the cron Worker's metrics show runs that exceeded the CPU
limit, lower `CRON_BATCH_SIZE`. When Cloudflare cuts a run off, the
households already checked are saved, the one being checked loses its turn
and may get the same message twice, and the rest go first next time. If runs
are cut off even with `CRON_BATCH_SIZE` at 1, use the paid plan. That is most
likely for someone with many browsers subscribed, because each push message
is encrypted separately.

For more than a handful of households, use the paid plan (10,000 requests and
30 seconds of CPU per run) and raise both settings together, allowing about
five requests per household. For example, `CRON_BATCH_SIZE` 200 and
`CRON_MAX_SUBREQUESTS` 1000. The ceiling is 400 households per run.

## Hosting the web app separately

One Worker serving both the app and the API is the simplest setup and avoids
cross-site cookies. If you want the app on Cloudflare Pages instead:

1. Build it with the API's address:
   `BREEZEBOT_API_URL=https://api.example.com node scripts/build-web.mjs`
2. `npx wrangler pages deploy dist/web --project-name breezebot`
3. In `workers/api/wrangler.jsonc`, delete the `assets` block and set
   `APP_URL` and `ALLOWED_ORIGINS` to the app's address.

Keep both on one domain, such as `app.example.com` and `api.example.com`. If
they are on different sites (a `pages.dev` app with a `workers.dev` API, for
instance) the cookie needs `COOKIE_SAMESITE` set to `None`, and browsers that
block third-party cookies, Safari among them, won't stay signed in.

## Updating

```sh
git pull
cd workers && npm install
npm run migrate:remote
node ../scripts/build-web.mjs && npm run deploy:api && npm run deploy:cron
```

Keep that order. The new code expects the new tables and columns, and an
update only ever adds them, so the old code carries on working until it is
replaced. Deployed the other way round, every request fails until the
migration has run.

Deploy both Workers each time: they share code, and have to agree about what
a house should do.

## What is stored

For each person: their email address, name if Google or Apple gave one,
settings, home location, 400 days of advice history, and push subscriptions.
Session cookies and sign-in links are stored only as hashes. **Delete
account** in the app removes all of it at once.

Three things are kept separately and clear by themselves:

- The email address each sign-in link was sent to, for about two days, even
  if nobody uses the link.
- Rate-limit counters, under a hash of the email or network address, for
  about an hour.
- Weather lookups. Which forecast area a home is in is cached under its
  coordinates for up to 7 days. Deleting an account removes the entry for its
  saved home, but not for other places the person looked up or used before.
