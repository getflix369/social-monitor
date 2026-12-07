/**
 * Optional Instant YouTube WebSub (PubSubHubbub) Receiver — Cloudflare Worker
 *
 * Gives sub-second push alerts to Telegram whenever a tracked YouTube channel publishes a video.
 * Works alongside the 5-minute GitHub Actions RSS safety net (hybrid mode).
 *
 * Required Cloudflare Worker Secrets:
 *   - TELEGRAM_BOT_TOKEN
 *   - TELEGRAM_CHAT_ID
 * Optional:
 *   - YOUTUBE_WEBSUB_SECRET (verifies X-Hub-Signature HMAC-SHA1)
 */

async function verifyHubSignature(rawBody, signatureHeader, secret) {
  if (!secret) return true;
  if (!signatureHeader || !signatureHeader.startsWith("sha1=")) return false;
  const expectedHex = signatureHeader.slice(5).trim().toLowerCase();
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-1" },
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(rawBody));
  const actualHex = [...new Uint8Array(sigBuf)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  return actualHex === expectedHex;
}

function extractTag(xml, tagName) {
  const re = new RegExp(`<${tagName}[^>]*>([\\s\\S]*?)</${tagName}>`, "i");
  const m = xml.match(re);
  return m ? m[1].trim() : "";
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // 1. PubSubHubbub subscription verification challenge
    if (request.method === "GET") {
      const challenge = url.searchParams.get("hub.challenge");
      if (challenge) {
        return new Response(challenge, { status: 200, headers: { "Content-Type": "text/plain" } });
      }
      return new Response("Al-Marsad YouTube WebSub Receiver Active", { status: 200 });
    }

    // 2. Real-time Atom XML push notification from YouTube
    if (request.method === "POST") {
      const rawXml = await request.text();
      const sig = request.headers.get("X-Hub-Signature") || "";
      const valid = await verifyHubSignature(rawXml, sig, env.YOUTUBE_WEBSUB_SECRET || "");
      if (!valid) {
        return new Response("Invalid signature", { status: 403 });
      }

      const videoId = extractTag(rawXml, "yt:videoId");
      if (!videoId) {
        return new Response("OK (no videoId)", { status: 200 });
      }

      const entryMatch = rawXml.match(/<entry>([\s\S]*?)<\/entry>/i);
      const entryXml = entryMatch ? entryMatch[1] : rawXml;
      const title = extractTag(entryXml, "title");
      const author = extractTag(entryXml, "name") || "قناة يوتيوب";
      const videoUrl = `https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`;

      if (env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID) {
        const msg =
          `⚡ <b>إشعار يوتيوب لحظي (WebSub)</b>\n` +
          `📺 <b>القناة:</b> ${escapeHtml(author)}\n` +
          `🎬 <b>العنوان:</b> ${escapeHtml(title)}\n\n` +
          `🔗 <a href="${videoUrl}">مشاهدة الفيديو الآن</a>`;

        await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            chat_id: env.TELEGRAM_CHAT_ID,
            text: msg,
            parse_mode: "HTML",
          }),
        });
      }

      return new Response("OK", { status: 200 });
    }

    return new Response("Method Not Allowed", { status: 405 });
  },
};
