// Fares from Singapore service worker.
// - Precache the app shell, brand icons and city photos.
// - Navigation: network-first, fall back to cached "/".
// - /api/summary: network-first; on success cache a copy; on failure serve the
//   cached copy with an added "X-From-Cache: 1" response header (the page turns
//   that into an "Offline · last check" stamp).
// - Brand icons, photos and the manifest: cache-first. Every other request
//   (other /api/* calls, details.html assets) goes straight to the network so
//   it is never served stale. Non-GET requests are never handled.
const VERSION = "fares-v2";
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
  "/photos/hkg.jpg",
  "/photos/hkg-s.jpg",
  "/photos/sha.jpg",
  "/photos/sha-s.jpg",
  "/photos/tyo.jpg",
  "/photos/tyo-s.jpg",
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

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return; // never touch non-GET

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // leave cross-origin alone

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