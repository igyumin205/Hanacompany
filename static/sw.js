// 하나컴퍼니 관리 PWA Service Worker
// - API(/api/*)는 절대 캐시하지 않고 네트워크로 직행한다.
// - 앱 셸(/)은 network-first + 짧은 타임아웃, 실패/오프라인일 때만 마지막 성공 HTML로 폴백한다.
//   (예전처럼 무조건 fetch 만 넘기면 네트워크가 느리거나 끊길 때 흰 화면/무한 대기가 됐다.)
const CACHE_NAME = "hana-shell-2027-01-02-v1";
const SHELL_URL = "/";
const NAV_TIMEOUT_MS = 6500;

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.add(new Request(SHELL_URL, { cache: "reload" })))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function timeoutFetch(req, ms) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("timeout")), ms);
    fetch(req).then(
      (res) => {
        clearTimeout(timer);
        resolve(res);
      },
      (err) => {
        clearTimeout(timer);
        reject(err);
      }
    );
  });
}

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  let url;
  try {
    url = new URL(req.url);
  } catch (err) {
    return;
  }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return; // API 는 항상 네트워크 직행

  if (req.mode === "navigate") {
    e.respondWith(
      (async () => {
        const cache = await caches.open(CACHE_NAME);
        try {
          const res = await timeoutFetch(req, NAV_TIMEOUT_MS);
          if (res && res.ok) {
            cache.put(SHELL_URL, res.clone()).catch(() => {});
          }
          return res;
        } catch (err) {
          const cached = await cache.match(SHELL_URL);
          if (cached) return cached;
          return new Response(
            '<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#0c0d10;color:#f5f6fa;font-family:system-ui,sans-serif;text-align:center;padding:48px 20px"><h3>하나컴퍼니</h3><p>서버에 연결할 수 없습니다.<br>인터넷 연결을 확인한 뒤 다시 열어 주세요.</p><button onclick="location.reload()" style="margin-top:12px;padding:10px 18px;border:0;border-radius:10px;background:#E5C878;font-weight:700">다시 시도</button></body></html>',
            { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
          );
        }
      })()
    );
    return;
  }

  // manifest·아이콘 등 정적 파일: 캐시 우선 + 백그라운드 갱신
  if (url.pathname === "/manifest.json" || /\.(png|ico|svg)$/.test(url.pathname)) {
    e.respondWith(
      (async () => {
        const cache = await caches.open(CACHE_NAME);
        const cached = await cache.match(req);
        const refresh = fetch(req)
          .then((res) => {
            if (res && res.ok) cache.put(req, res.clone()).catch(() => {});
            return res;
          })
          .catch(() => null);
        if (cached) {
          refresh.catch(() => {});
          return cached;
        }
        return (await refresh) || Response.error();
      })()
    );
  }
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
    tag: data.tag || "hc-" + (data.channel || "chat"),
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
  const targetUrl = e.notification.data && e.notification.data.url ? e.notification.data.url : "/";
  e.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client) {
          try {
            client.navigate(targetUrl);
          } catch (err) {}
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
