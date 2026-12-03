document.addEventListener("DOMContentLoaded", () => {
    const settings = document.getElementById("notification-settings");
    const form = document.getElementById("notification-settings-form");
    const enableButton = document.getElementById("enable-push-notifications");
    const disableButton = document.getElementById("disable-push-notifications");
    const status = document.getElementById("push-notification-status");
    if (!settings || !form || !enableButton || !disableButton || !status) {
        return;
    }

    const apiUrl = settings.dataset.apiUrl;
    const publicKey = settings.dataset.publicKey;
    const configured = settings.dataset.configured === "true";
    const dayBeforeInput = form.elements.namedItem("remind_day_before");
    const halfHourInput = form.elements.namedItem("remind_half_hour");
    const csrfToken = form.elements.namedItem("csrfmiddlewaretoken").value;
    let registration = null;
    let subscription = null;

    function setStatus(message, isError = false) {
        status.textContent = message;
        status.classList.toggle("notification-settings-status--error", isError);
    }

    function updateButtons() {
        enableButton.textContent = subscription
            ? "Guardar preferencias"
            : "Activar notificaciones";
        disableButton.hidden = !subscription;
    }

    function decodeApplicationServerKey(key) {
        const padded = `${key}${"=".repeat((4 - (key.length % 4)) % 4)}`;
        const decoded = atob(padded.replace(/-/g, "+").replace(/_/g, "/"));
        return Uint8Array.from(decoded, (character) => character.charCodeAt(0));
    }

    async function sendAction(action, data = {}) {
        const response = await fetch(apiUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken,
            },
            body: JSON.stringify({ action, ...data }),
        });
        const result = await response.json();
        if (!response.ok) {
            throw new Error(result.error || "No se pudo actualizar la suscripción.");
        }
        return result;
    }

    async function loadSubscription() {
        subscription = await registration.pushManager.getSubscription();
        if (!subscription) {
            updateButtons();
            return;
        }

        const result = await sendAction("status", { endpoint: subscription.endpoint });
        if (result.subscribed) {
            dayBeforeInput.checked = result.remind_day_before;
            halfHourInput.checked = result.remind_half_hour;
            setStatus("Las notificaciones están activadas en este dispositivo.");
        } else {
            setStatus("Este dispositivo aún no está vinculado a la cuenta actual.");
        }
        updateButtons();
    }

    if (
        !configured
        || !("serviceWorker" in navigator)
        || !("PushManager" in window)
        || !("Notification" in window)
    ) {
        enableButton.disabled = true;
        setStatus(
            configured
                ? "Este navegador no admite notificaciones push."
                : "El servicio de notificaciones todavía no está configurado.",
            true,
        );
        return;
    }

    navigator.serviceWorker.ready
        .then(async (readyRegistration) => {
            registration = readyRegistration;
            await loadSubscription();
            enableButton.disabled = false;
        })
        .catch(() => {
            enableButton.disabled = true;
            setStatus("No se pudo preparar el service worker para las notificaciones.", true);
        });

    enableButton.addEventListener("click", async () => {
        if (!registration) {
            return;
        }
        enableButton.disabled = true;
        setStatus("Actualizando las preferencias…");
        try {
            if (Notification.permission === "denied") {
                throw new Error("El permiso está bloqueado. Actívalo en los ajustes del navegador.");
            }
            if (!subscription) {
                const permission = await Notification.requestPermission();
                if (permission !== "granted") {
                    throw new Error("No se concedió permiso para mostrar notificaciones.");
                }
                subscription = await registration.pushManager.subscribe({
                    userVisibleOnly: true,
                    applicationServerKey: decodeApplicationServerKey(publicKey),
                });
            }
            await sendAction("subscribe", {
                subscription: subscription.toJSON(),
                remind_day_before: dayBeforeInput.checked,
                remind_half_hour: halfHourInput.checked,
            });
            setStatus("Preferencias guardadas y notificaciones activadas en este dispositivo.");
        } catch (error) {
            setStatus(error.message || "No se pudieron activar las notificaciones.", true);
        } finally {
            enableButton.disabled = false;
            updateButtons();
        }
    });

    disableButton.addEventListener("click", async () => {
        disableButton.disabled = true;
        try {
            await sendAction("unsubscribe", { endpoint: subscription.endpoint });
            await subscription.unsubscribe();
            subscription = null;
            setStatus("Notificaciones desactivadas en este dispositivo.");
        } catch (error) {
            setStatus(error.message || "No se pudieron desactivar las notificaciones.", true);
        } finally {
            disableButton.disabled = false;
            updateButtons();
        }
    });
});
