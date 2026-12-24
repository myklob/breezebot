/**
 * Web Push on WebCrypto: message encryption (RFC 8291, `aes128gcm` from
 * RFC 8188) and VAPID server identification (RFC 8292).
 *
 * The Python backend leans on pywebpush for this; a Worker has no such
 * library to hand, and the two RFCs are short. `test/webpush.test.ts`
 * checks the encryption against the worked example in RFC 8291 and the
 * VAPID token by verifying its signature.
 */
import { b64urlDecode, b64urlEncode, concatBytes, utf8 } from "./crypto";
import type { OutboundFetch } from "./http";

// How long a push service should hold a message for a phone that's offline.
// An "open the windows" that arrives the next afternoon is worse than none.
export const PUSH_TTL_S = 4 * 60 * 60;
// Push services reject tokens valid for more than 24 hours.
const VAPID_LIFETIME_S = 12 * 60 * 60;
// One record holds the whole message; this is the size the RFC's example uses.
const RECORD_SIZE = 4096;
const P256_POINT_BYTES = 65;
const AUTH_SECRET_BYTES = 16;

export interface PushTarget {
  endpoint: string;
  /** The browser's P-256 public key, base64url (uncompressed point). */
  p256dh: string;
  /** The subscription's 16-byte auth secret, base64url. */
  auth: string;
}

export interface VapidKeys {
  /** base64url uncompressed P-256 point: what the browser gets as applicationServerKey. */
  publicKey: string;
  /** base64url 32-byte private scalar. */
  privateKey: string;
  /** "mailto:…" or an https URL: how a push service can reach the operator. */
  subject: string;
}

/** Decode a browser's subscription keys, or throw saying which one is wrong. */
export function decodeSubscriptionKeys(p256dh: unknown, auth: unknown): { p256dh: Uint8Array; auth: Uint8Array } {
  let point: Uint8Array;
  let secret: Uint8Array;
  try {
    if (typeof p256dh !== "string") throw new Error();
    point = b64urlDecode(p256dh);
  } catch {
    throw new Error("keys.p256dh: must be a base64url P-256 public key");
  }
  if (point.length !== P256_POINT_BYTES || point[0] !== 0x04) {
    throw new Error("keys.p256dh: must be a base64url P-256 public key");
  }
  try {
    if (typeof auth !== "string") throw new Error();
    secret = b64urlDecode(auth);
  } catch {
    throw new Error("keys.auth: must be a base64url 16-byte secret");
  }
  if (secret.length !== AUTH_SECRET_BYTES) throw new Error("keys.auth: must be a base64url 16-byte secret");
  return { p256dh: point, auth: secret };
}

async function hkdf(salt: Uint8Array, ikm: Uint8Array, info: Uint8Array, bytes: number): Promise<Uint8Array> {
  const key = await crypto.subtle.importKey("raw", ikm, "HKDF", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt, info }, key, bytes * 8);
  return new Uint8Array(bits);
}

/** A P-256 private key as a JWK, from the raw scalar and its public point. */
function privateJwk(scalar: Uint8Array, point: Uint8Array): JsonWebKey {
  if (scalar.length !== 32) throw new Error("the private key must be a base64url 32-byte value");
  if (point.length !== P256_POINT_BYTES || point[0] !== 0x04) {
    throw new Error("the public key must be a base64url uncompressed P-256 point");
  }
  return {
    kty: "EC",
    crv: "P-256",
    d: b64urlEncode(scalar),
    x: b64urlEncode(point.slice(1, 33)),
    y: b64urlEncode(point.slice(33, 65)),
  };
}

export interface EncryptOptions {
  /** Fixed salt and sender key, to reproduce the RFC's example. Real sends
   * leave these out and get fresh random values for every message. */
  salt?: Uint8Array;
  senderPrivateKey?: Uint8Array;
  senderPublicKey?: Uint8Array;
}

/**
 * Encrypt `plaintext` for one subscription. Returns the request body: the
 * `aes128gcm` header (salt, record size, our ephemeral public key) followed
 * by a single encrypted record.
 */
export async function encryptPayload(
  plaintext: Uint8Array,
  uaPublic: Uint8Array,
  authSecret: Uint8Array,
  options: EncryptOptions = {},
): Promise<Uint8Array> {
  // The record must fit the declared size: plaintext + 1 delimiter + 16 tag.
  if (plaintext.length > RECORD_SIZE - 17) throw new Error("push payload is too large");

  let senderPrivate: CryptoKey;
  let asPublic: Uint8Array;
  if (options.senderPrivateKey && options.senderPublicKey) {
    asPublic = options.senderPublicKey;
    senderPrivate = await crypto.subtle.importKey(
      "jwk",
      privateJwk(options.senderPrivateKey, asPublic),
      { name: "ECDH", namedCurve: "P-256" },
      false,
      ["deriveBits"],
    );
  } else {
    const pair = (await crypto.subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, true, [
      "deriveBits",
    ])) as CryptoKeyPair;
    senderPrivate = pair.privateKey;
    asPublic = new Uint8Array((await crypto.subtle.exportKey("raw", pair.publicKey)) as ArrayBuffer);
  }

  const receiver = await crypto.subtle.importKey(
    "raw",
    uaPublic,
    { name: "ECDH", namedCurve: "P-256" },
    false,
    [],
  );
  const ecdhSecret = new Uint8Array(
    // The Workers type definitions spell this field `$public`; at run time
    // it is the standard `public`.
    await crypto.subtle.deriveBits({ name: "ECDH", public: receiver } as any, senderPrivate, 256),
  );

  // RFC 8291 section 3.4: mix in the auth secret and both public keys, so
  // only this subscription can derive the content key.
  const keyInfo = concatBytes(utf8("WebPush: info\0"), uaPublic, asPublic);
  const ikm = await hkdf(authSecret, ecdhSecret, keyInfo, 32);

  // RFC 8188 section 2.2: content key and nonce for the first (only) record.
  const salt = options.salt ?? crypto.getRandomValues(new Uint8Array(16));
  const cek = await hkdf(salt, ikm, utf8("Content-Encoding: aes128gcm\0"), 16);
  const nonce = await hkdf(salt, ikm, utf8("Content-Encoding: nonce\0"), 12);

  const key = await crypto.subtle.importKey("raw", cek, "AES-GCM", false, ["encrypt"]);
  // 0x02 marks the last record; no further padding.
  const record = concatBytes(plaintext, new Uint8Array([0x02]));
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt({ name: "AES-GCM", iv: nonce, tagLength: 128 }, key, record),
  );

  const header = new Uint8Array(16 + 4 + 1 + asPublic.length);
  header.set(salt, 0);
  new DataView(header.buffer).setUint32(16, RECORD_SIZE);
  header[20] = asPublic.length;
  header.set(asPublic, 21);
  return concatBytes(header, ciphertext);
}

/**
 * The `Authorization` header that identifies this server to a push service:
 * a short-lived ES256 JWT naming the service's origin, plus our public key.
 */
export async function vapidAuthorization(endpoint: string, vapid: VapidKeys, nowEpoch: number): Promise<string> {
  const publicPoint = b64urlDecode(vapid.publicKey);
  const key = await crypto.subtle.importKey(
    "jwk",
    privateJwk(b64urlDecode(vapid.privateKey), publicPoint),
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["sign"],
  );
  const encode = (value: unknown): string => b64urlEncode(utf8(JSON.stringify(value)));
  const signingInput =
    encode({ typ: "JWT", alg: "ES256" }) +
    "." +
    encode({ aud: new URL(endpoint).origin, exp: nowEpoch + VAPID_LIFETIME_S, sub: vapid.subject });
  // WebCrypto returns r||s, which is exactly the form a JWS signature takes.
  const signature = new Uint8Array(
    await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, utf8(signingInput)),
  );
  return `vapid t=${signingInput}.${b64urlEncode(signature)}, k=${b64urlEncode(publicPoint)}`;
}

/**
 * Deliver one encrypted message. Returns the push service's HTTP status:
 * 2xx is delivered (or queued), 404 and 410 mean the subscription is gone
 * for good and should be forgotten.
 */
export async function sendWebPush(
  fetcher: OutboundFetch,
  target: PushTarget,
  payload: string,
  vapid: VapidKeys,
  nowEpoch: number,
): Promise<number> {
  const keys = decodeSubscriptionKeys(target.p256dh, target.auth);
  const body = await encryptPayload(utf8(payload), keys.p256dh, keys.auth);
  const response = await fetcher(target.endpoint, {
    method: "POST",
    headers: {
      Authorization: await vapidAuthorization(target.endpoint, vapid, nowEpoch),
      "Content-Encoding": "aes128gcm",
      "Content-Type": "application/octet-stream",
      TTL: String(PUSH_TTL_S),
      Urgency: "high",
      // Lets the service replace an undelivered message with a newer one, so
      // a phone that was off overnight gets the latest advice, not all of it.
      Topic: "breezebot",
    },
    body,
  });
  // Nothing in the reply is needed; release the connection.
  await response.body?.cancel();
  return response.status;
}
