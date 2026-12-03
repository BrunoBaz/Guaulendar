{% load static %}/* Service worker de Guaulendar.
   Se sirve desde la raíz (/sw.js) para poder controlar toda la aplicación. */
const VERSION = "{{ asset_version }}";
const CACHE_NAME = `guaulendar-${VERSION}`;
const STATIC_PREFIX = "{% get_static_prefix %}";
const OFFLINE_URL = "{% url 'offline' %}";
const PRECACHE_URLS = [
    OFFLINE_URL,
    "{% static 'css/style.css' %}",
    "{% static 'js/pwa.js' %}",
];

self.addEventListener("install", (event) => {
    event.waitUntil(
        caches
            .open(CACHE_NAME)
            .then((cache) => cache.addAll(PRECACHE_URLS))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches
            .keys()
            .then((keys) =>
                Promise.all(
                    keys
                        .filter((key) => key !== CACHE_NAME)
                        .map((key) => caches.delete(key))
                )
            )
            .then(() => self.clients.claim())
    );
});

self.addEventListener("fetch", (event) => {
    const request = event.request;
    // Solo se cachean lecturas: los formularios y la sesión van siempre a la red.
    if (request.method !== "GET") {
        return;
    }
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) {
        return;
    }

    // Pantallas: primero la red; sin conexión, el aviso offline. El HTML no se
    // guarda porque contiene los datos privados de cada negocio.
    if (request.mode === "navigate") {
        event.respondWith(fetch(request).catch(() => caches.match(OFFLINE_URL)));
        return;
    }

    // Recursos estáticos: caché primero, revalidando en segundo plano.
    if (url.pathname.startsWith(STATIC_PREFIX)) {
        event.respondWith(
            caches.match(request).then((cached) => {
                const network = fetch(request)
                    .then((response) => {
                        if (response && response.status === 200) {
                            const copy = response.clone();
                            caches
                                .open(CACHE_NAME)
                                .then((cache) => cache.put(request, copy));
                        }
                        return response;
                    })
                    .catch(() => cached);
                return cached || network;
            })
        );
    }
});

self.addEventListener("push", (event) => {
    let payload = {};
    if (event.data) {
        try {
            payload = event.data.json();
        } catch {
            payload = { body: event.data.text() };
        }
    }
    if (!payload || typeof payload !== "object") {
        payload = {};
    }

    event.waitUntil(
        self.registration.showNotification(payload.title || "Guaulendar", {
            body: payload.body || "Tienes un próximo recordatorio de cita.",
            icon: `${STATIC_PREFIX}images/guaulendar-android-icon-192.png`,
            badge: `${STATIC_PREFIX}images/guaulendar-notification-badge.png`,
            tag: payload.tag || "guaulendar-appointment-reminder",
            data: { url: payload.url || "/" },
        }),
    );
});

self.addEventListener("notificationclick", (event) => {
    event.notification.close();
    const targetUrl = new URL(event.notification.data?.url || "/", self.location.origin);
    if (targetUrl.origin !== self.location.origin) {
        return;
    }

    event.waitUntil(
        self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
            const appWindow = clients.find((client) => new URL(client.url).origin === self.location.origin);
            if (appWindow) {
                appWindow.navigate(targetUrl.href);
                return appWindow.focus();
            }
            return self.clients.openWindow(targetUrl.href);
        }),
    );
});
