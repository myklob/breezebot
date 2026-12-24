/**
 * Web Push crypto, checked against published values rather than against
 * itself: the worked example in RFC 8291 (section 5 and appendix A) for the
 * payload encryption, and an independent verifier for the VAPID token.
 */
import { decodeJwt, decodeProtectedHeader, importJWK, jwtVerify } from "jose";
import { describe, expect, it } from "vitest";

import { b64urlDecode, b64urlEncode, concatBytes, utf8 } from "../lib/crypto";
import {
  decodeSubscriptionKeys,
  encryptPayload,
  PUSH_TTL_S,
  sendWebPush,
  vapidAuthorization,
} from "../lib/webpush";

// RFC 8291, appendix A.
const RFC = {
  plaintext: "When I grow up, I want to be a watermelon",
  asPublic: "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8",
  asPrivate: "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw",
  uaPublic: "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
  uaPrivate: "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94",
  salt: "DGv6ra1nlYgDCS1FRnbzlw",
  auth: "BTBZMqHH6r4Tts7J_aSIgg",
  body:
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml" +
    "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT" +
    "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN",
};

async function hkdf(salt: Uint8Array, ikm: Uint8Array, info: Uint8Array, bytes: number): Promise<Uint8Array> {
  const key = await crypto.subtle.importKey("raw", ikm, "HKDF", false, ["deriveBits"]);
  return new Uint8Array(
    await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt, info }, key, bytes * 8),
  );
}

/** What a browser does with a push message: RFC 8291 from the receiving side. */
async function decrypt(body: Uint8Array, uaPrivate: string, uaPublic: string, auth: string): Promise<string> {
  const salt = body.slice(0, 16);
  const idLength = body[20] as number;
  const asPublic = body.slice(21, 21 + idLength);
  const ciphertext = body.slice(21 + idLength);
  const point = b64urlDecode(uaPublic);
  const privateKey = await crypto.subtle.importKey(
    "jwk",
    {
      kty: "EC", crv: "P-256", d: uaPrivate,
      x: b64urlEncode(point.slice(1, 33)), y: b64urlEncode(point.slice(33, 65)),
    },
    { name: "ECDH", namedCurve: "P-256" },
    false,
    ["deriveBits"],
  );
  const sender = await crypto.subtle.importKey("raw", asPublic, { name: "ECDH", namedCurve: "P-256" }, false, []);
  const secret = new Uint8Array(
    await crypto.subtle.deriveBits({ name: "ECDH", public: sender } as any, privateKey, 256),
  );
  const ikm = await hkdf(b64urlDecode(auth), secret, concatBytes(utf8("WebPush: info\0"), point, asPublic), 32);
  const cek = await hkdf(salt, ikm, utf8("Content-Encoding: aes128gcm\0"), 16);
  const nonce = await hkdf(salt, ikm, utf8("Content-Encoding: nonce\0"), 12);
  const key = await crypto.subtle.importKey("raw", cek, "AES-GCM", false, ["decrypt"]);
  const record = new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv: nonce }, key, ciphertext));
  expect(record[record.length - 1]).toBe(0x02);
  return new TextDecoder().decode(record.slice(0, -1));
}

async function vapidPair(): Promise<{ publicKey: string; privateKey: string }> {
  const pair = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, [
    "sign", "verify",
  ])) as CryptoKeyPair;
  const jwk = (await crypto.subtle.exportKey("jwk", pair.privateKey)) as JsonWebKey;
  const publicPoint = new Uint8Array((await crypto.subtle.exportKey("raw", pair.publicKey)) as ArrayBuffer);
  // The same pair of strings `nightcool web-push-keys` prints.
  return { publicKey: b64urlEncode(publicPoint), privateKey: jwk.d as string };
}

describe("RFC 8291 payload encryption", () => {
  it("reproduces the RFC's example byte for byte", async () => {
    const body = await encryptPayload(utf8(RFC.plaintext), b64urlDecode(RFC.uaPublic), b64urlDecode(RFC.auth), {
      salt: b64urlDecode(RFC.salt),
      senderPrivateKey: b64urlDecode(RFC.asPrivate),
      senderPublicKey: b64urlDecode(RFC.asPublic),
    });
    expect(b64urlEncode(body)).toBe(RFC.body);
  });

  it("produces messages the receiver can decrypt, with a fresh key and salt each time", async () => {
    const message = JSON.stringify({ title: "Open the windows", body: "Outdoor 64.0°F — cooler than inside." });
    const first = await encryptPayload(utf8(message), b64urlDecode(RFC.uaPublic), b64urlDecode(RFC.auth));
    const second = await encryptPayload(utf8(message), b64urlDecode(RFC.uaPublic), b64urlDecode(RFC.auth));
    expect(await decrypt(first, RFC.uaPrivate, RFC.uaPublic, RFC.auth)).toBe(message);
    expect(await decrypt(second, RFC.uaPrivate, RFC.uaPublic, RFC.auth)).toBe(message);
    expect(b64urlEncode(first)).not.toBe(b64urlEncode(second));
    // Header: 16-byte salt, record size 4096, then our 65-byte public key.
    expect(new DataView(first.buffer).getUint32(16)).toBe(4096);
    expect(first[20]).toBe(65);
  });

  it("refuses a payload that would not fit in one record", async () => {
    await expect(
      encryptPayload(new Uint8Array(5000), b64urlDecode(RFC.uaPublic), b64urlDecode(RFC.auth)),
    ).rejects.toThrow("too large");
  });

  it("rejects malformed subscription keys", () => {
    expect(() => decodeSubscriptionKeys("AAAA", RFC.auth)).toThrow("keys.p256dh");
    expect(() => decodeSubscriptionKeys(RFC.uaPublic, "AAAA")).toThrow("keys.auth");
    expect(() => decodeSubscriptionKeys(RFC.uaPublic, 12)).toThrow("keys.auth");
    expect(() => decodeSubscriptionKeys("not base64!", RFC.auth)).toThrow("keys.p256dh");
    expect(decodeSubscriptionKeys(RFC.uaPublic, RFC.auth).p256dh.length).toBe(65);
  });
});

describe("VAPID", () => {
  it("signs a JWT that verifies against the public key, with the right claims", async () => {
    const keys = await vapidPair();
    const now = 1_784_000_000;
    const header = await vapidAuthorization(
      "https://push.example.net/send/abc123",
      { ...keys, subject: "mailto:ops@example.com" },
      now,
    );
    const match = /^vapid t=([A-Za-z0-9_.-]+), k=([A-Za-z0-9_-]+)$/.exec(header);
    expect(match).not.toBeNull();
    const [, token, k] = match as RegExpExecArray;
    expect(k).toBe(keys.publicKey);

    const point = b64urlDecode(keys.publicKey);
    const publicKey = await importJWK(
      { kty: "EC", crv: "P-256", x: b64urlEncode(point.slice(1, 33)), y: b64urlEncode(point.slice(33, 65)) },
      "ES256",
    );
    const verified = await jwtVerify(token as string, publicKey, {
      audience: "https://push.example.net",
      currentDate: new Date(now * 1000),
    });
    expect(verified.payload.sub).toBe("mailto:ops@example.com");
    expect(verified.payload.exp).toBe(now + 12 * 3600);
    expect(decodeProtectedHeader(token as string)).toEqual({ typ: "JWT", alg: "ES256" });
  });

  it("does not verify against a different key", async () => {
    const keys = await vapidPair();
    const other = await vapidPair();
    const header = await vapidAuthorization("https://push.example.net/x", { ...keys, subject: "mailto:ops@example.com" }, 1_784_000_000);
    const token = (/t=([^,]+),/.exec(header) as RegExpExecArray)[1] as string;
    const point = b64urlDecode(other.publicKey);
    const wrongKey = await importJWK(
      { kty: "EC", crv: "P-256", x: b64urlEncode(point.slice(1, 33)), y: b64urlEncode(point.slice(33, 65)) },
      "ES256",
    );
    await expect(jwtVerify(token, wrongKey, { currentDate: new Date(1_784_000_000_000) })).rejects.toThrow();
    expect(decodeJwt(token).aud).toBe("https://push.example.net");
  });

  it("rejects a private key that is not a 32-byte scalar", async () => {
    const keys = await vapidPair();
    await expect(
      vapidAuthorization("https://push.example.net/x", { ...keys, privateKey: "AAAA", subject: "mailto:ops@example.com" }, 0),
    ).rejects.toThrow("32-byte");
  });
});

describe("sendWebPush", () => {
  it("posts an encrypted body with the headers a push service expects", async () => {
    const keys = await vapidPair();
    const calls: { url: string; init: RequestInit }[] = [];
    const status = await sendWebPush(
      async (url, init = {}) => {
        calls.push({ url, init });
        return new Response(null, { status: 201 });
      },
      { endpoint: "https://push.example.net/send/abc123", p256dh: RFC.uaPublic, auth: RFC.auth },
      JSON.stringify({ title: "Open the windows", body: "Now.", tag: "breezebot", url: "/" }),
      { ...keys, subject: "mailto:ops@example.com" },
      1_784_000_000,
    );
    expect(status).toBe(201);
    expect(calls).toHaveLength(1);
    const { url, init } = calls[0] as { url: string; init: RequestInit };
    expect(url).toBe("https://push.example.net/send/abc123");
    expect(init.method).toBe("POST");
    const headers = init.headers as Record<string, string>;
    expect(headers.TTL).toBe(String(PUSH_TTL_S));
    expect(PUSH_TTL_S).toBe(4 * 60 * 60);
    expect(headers.Urgency).toBe("high");
    expect(headers["Content-Encoding"]).toBe("aes128gcm");
    expect(headers.Authorization).toMatch(/^vapid t=.+, k=.+$/);
    const sent = JSON.parse(await decrypt(init.body as Uint8Array, RFC.uaPrivate, RFC.uaPublic, RFC.auth));
    expect(sent).toEqual({ title: "Open the windows", body: "Now.", tag: "breezebot", url: "/" });
  });
});
