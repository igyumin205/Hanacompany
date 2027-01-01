self.addEventListener("install", (e) => {
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (e) => {
  e.respondWith(fetch(e.request));
});

self.addEventListener("push", (e) => {
  let data = {};
  try {
    data = e.data ? e.data.json() : {};
  } catch (err) {
    data = { title: "하나컴퍼니", body: e.data ? e.data.text() : "새 메시지가 도착했습니다." };
  }
  const title = data.title || "하나컴퍼니";
  const badgeCount = Number(data.badge || 0);
  const options = {
    body: data.body || "새 메시지가 도착했습니다.",
    icon: "/icon-192.png",
    badge: "/icon-192.png",
    tag: data.tag || ("hc-" + (data.channel || "chat")),
    renotify: !data.silent,
    silent: !!data.silent,
    data: {
      url: data.url || "/",
      channel: data.channel || "meeting",
    },
  };
  const tasks = [self.registration.showNotification(title, options)];
  if (self.registration.setAppBadge) {
    if (badgeCount > 0) {
      tasks.push(self.registration.setAppBadge(badgeCount).catch(() => {}));
    } else if (self.registration.clearAppBadge) {
      tasks.push(self.registration.clearAppBadge().catch(() => {}));
    }
  }
  e.waitUntil(Promise.all(tasks));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const targetUrl = (e.notification.data && e.notification.data.url) ? e.notification.data.url : "/";
  e.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client) {
          try { client.navigate(targetUrl); } catch (err) {}
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
