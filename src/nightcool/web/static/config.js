// Which backend the app talks to. Empty means "the server this page came
// from", which is right for `nightcool run` and for a Worker that serves
// the app itself. scripts/build-web.mjs rewrites this file when the app is
// hosted separately from its API.
window.BREEZEBOT_API_URL = "";
