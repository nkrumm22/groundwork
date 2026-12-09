/* Groundwork service worker.
   Network-first for the page (so your edits show up as soon as the phone
   can reach the server), but only for a moment: on a weak signal it gives
   up and opens the cached copy instead of sitting on a blank screen.
   Cache-first for icons and the manifest. Everything still works with no
   connection at all. */

const V = "groundwork-v6";
const SHELL = ["./", "./index.html", "./manifest.json", "./icon-192.png", "./icon-512.png"];

// How long a launch waits on the network before opening the cached copy.
const PAGE_WAIT = 1500;

self.addEventListener("install", e => {
  e.waitUntil(
    caches.open(V)
      .then(c => c.addAll(SHELL))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting())   // a missing icon shouldn't block install
  );
});

self.addEventListener("activate", e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== V).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

/* Fetch and keep a copy — but never cache an error page over a good one. */
function fetchAndStore(req) {
  return fetch(req).then(res => {
    if (res.ok) {
      const copy = res.clone();
      caches.open(V).then(c => c.put(req, copy));
    }
    return res;
  });
}

const cachedPage = req =>
  caches.match(req).then(hit => hit || caches.match("./index.html"));

self.addEventListener("fetch", e => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.includes("/api/")) return;   // sync talks to the server live, never from cache

  const isPage = req.mode === "navigate" || req.destination === "document"
                 || req.url.endsWith(".html");

  if (isPage) {
    const net = fetchAndStore(req);
    e.waitUntil(net.catch(() => {}));    // a slow fetch still finishes and refreshes the cache
    e.respondWith((async () => {
      const timeout = new Promise(r => setTimeout(r, PAGE_WAIT));
      try {
        const first = await Promise.race([net, timeout]);   // undefined if it timed out
        if (first) return first;
      } catch (_) { /* offline */ }
      return (await cachedPage(req)) || net;   // nothing cached yet: keep waiting
    })());
    return;
  }

  // Static assets — cache first, refresh in the background.
  e.respondWith(
    caches.match(req).then(hit => {
      const net = fetchAndStore(req).catch(() => hit);
      return hit || net;
    })
  );
});
