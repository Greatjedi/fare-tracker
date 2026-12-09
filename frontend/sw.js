// Fares from Singapore service worker.
// - Precache the app shell and brand files only (city photos are NOT precached:
//   self-hosters have other cities and a missing file would break SW install;
//   photos stay cache-first at runtime instead).
// - Navigation: network-first, fall back to cached "/".
// - /api/summary: network-first; on success cache a copy; on failure serve the
//   cached copy with an added "X-From-Cache: 1" response header (the page turns
//   that into an "Offline · last check" stamp).
// - /api/history and /api/push/*: never cached (live data; push endpoints are
//   bearer tokens). Everything else that is not a static asset goes straight
//   to the network. Non-GET requests are never handled.
// - push: always show a notification, with a generic fallback when the payload
//   is missing or unparsable.
const VERSION = "fares-v3";
const PRECACHE = [
  "/",
  "/index.html",
  "/manifest.webmanifest",
  "/brand/logo.svg",
  "/brand/favicon-32.png",
  "/brand/icon-192.png",
  "/brand/icon-512.png",
  "/brand/icon-maskable-512.png",
  "/brand/apple-touch-icon.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(VERSION).then((cache) => cache.addAll(PRECACHE)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Push payload: {"title","body","url","tag"} from the sender. Always notify:
// a missing or unparsable payload falls back to a generic line so the user is
// never left wondering whether alerts work.
self.addEventListener("push", (event) => {
  let title = "Fares: a fare is under your target";
  let body = "";
  let tag;
  let url = "/";
  try {
    const p = event.data ? event.data.json() : null;
    if (p && typeof p.title === "string" && p.title) {
      title = p.title;
      if (typeof p.body === "string") body = p.body;
      if (typeof p.tag === "string") tag = p.tag;
      if (typeof p.url === "string" && p.url.startsWith("/")) url = p.url;
    }
  } catch (_) {
    // keep the fallback title/body/url
  }
  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      tag,
      icon: "/brand/icon-192.png",
      badge: "/brand/favicon-32.png",
      data: { url },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: true })
      .then((list) => {
        for (const client of list) {
          if ("focus" in client) {
            client.focus();
            if ("navigate" in client) {
              try {
                return client.navigate(url);
              } catch (_) {
                /* fall through */
              }
            }
            return;
          }
        }
        return self.clients.openWindow(url);
      })
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return; // never touch non-GET

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // leave cross-origin alone

  // Live data and push endpoints are never cached, not even on navigation.
  if (url.pathname === "/api/history" || url.pathname.startsWith("/api/push/")) return;

  // Navigations: network-first, fall back to the cached app shell.
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          // Only the front page is the offline shell; caching other pages
          // under "/" would make the app open on the wrong page offline.
          if (res.ok && (url.pathname === "/" || url.pathname === "/index.html")) {
            const copy = res.clone();
            caches.open(VERSION).then((cache) => cache.put("/", copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match("/").then((cached) => cached || caches.match("/index.html")))
    );
    return;
  }

  // /api/summary: network-first with cached fallback tagged X-From-Cache: 1.
  if (url.pathname === "/api/summary") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res.ok) {
            const copy = res.clone();
            caches.open(VERSION).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(async () => {
          const cached = await caches.match(req);
          if (!cached) return new Response(JSON.stringify({ error: "offline" }), {
            status: 503, headers: { "Content-Type": "application/json" }
          });
          const body = await cached.clone().arrayBuffer();
          const headers = new Headers(cached.headers);
          headers.set("X-From-Cache", "1");
          return new Response(body, { status: cached.status, statusText: cached.statusText, headers });
        })
    );
    return;
  }

  // Cache-first only for static brand assets, photos and the manifest.
  // Everything else (other /api/* calls, details.html scripts) is left to the
  // network so data and code are never stale.
  const cacheable = url.pathname.startsWith("/brand/") ||
    url.pathname.startsWith("/photos/") || url.pathname === "/manifest.webmanifest";
  if (!cacheable) return;
  event.respondWith(
    caches.match(req).then(
      (cached) =>
        cached ||
        fetch(req).then((res) => {
          if (res.ok) {
            const copy = res.clone();
            caches.open(VERSION).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return res;
        })
    )
  );
});