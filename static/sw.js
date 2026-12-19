// Minimal service worker so the page can be installed as an app.
// It does not cache anything: converting and saving always need the server.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
