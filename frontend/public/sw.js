/* eslint-disable no-restricted-globals */
// Iter 100 — Service worker for real Web Push.
// Receives encrypted push payloads from the backend (signed with our
// VAPID private key) and shows a system notification — even if the
// user's tab is closed.

self.addEventListener("install", (event) => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  if (!event.data) return;
  let payload;
  try {
    payload = event.data.json();
  } catch (e) {
    payload = { title: "NDAKUBET", body: event.data.text() };
  }
  const title = payload.title || "NDAKUBET";
  const options = {
    body: payload.body || "",
    icon: payload.icon || "/ndakubet-logo.jpg",
    badge: "/ndakubet-logo.jpg",
    tag: payload.tag || "ndakubet",
    data: { url: payload.url || "/" },
    requireInteraction: false,
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      // If a tab is already open on our origin, focus it and navigate
      for (const client of clients) {
        if ("focus" in client) {
          client.focus();
          if ("navigate" in client) client.navigate(targetUrl).catch(() => {});
          return;
        }
      }
      // Otherwise open a new window
      if (self.clients.openWindow) return self.clients.openWindow(targetUrl);
    }),
  );
});
