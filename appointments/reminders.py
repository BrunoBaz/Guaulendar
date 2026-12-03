import json
import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.urls import reverse
from pywebpush import WebPushException, webpush

from invoicing.models import EmisorMember

from .models import Appointment, AppointmentReminderDelivery, PushSubscription

logger = logging.getLogger(__name__)

REMINDER_WINDOWS = (
	("DAY_BEFORE", timedelta(days=1), "remind_day_before"),
	("HALF_HOUR", timedelta(minutes=30), "remind_half_hour"),
)
REMINDER_GRACE_PERIOD = timedelta(minutes=15)
DELIVERY_LEASE = timedelta(minutes=5)
MAX_DELIVERY_ATTEMPTS = 10


def push_is_configured():
	return bool(
		settings.WEB_PUSH_VAPID_PUBLIC_KEY
		and settings.WEB_PUSH_VAPID_PRIVATE_KEY
		and settings.WEB_PUSH_VAPID_SUBJECT
	)


def dispatch_due_appointment_reminders(now=None):
	if not push_is_configured():
		raise ImproperlyConfigured("Web Push VAPID keys are not configured.")

	now = now or timezone.now()
	stats = {"considered": 0, "sent": 0, "failed": 0, "stale_subscriptions": 0}
	for reminder_type, offset, preference_field in REMINDER_WINDOWS:
		appointments = (
			Appointment.objects.filter(
				emisor__is_active=True,
				status__in=("PENDING", "CONFIRMED"),
				date__gte=now + offset - REMINDER_GRACE_PERIOD,
				date__lte=now + offset,
			)
			.select_related("dog", "emisor", "performed_by__user")
			.order_by("date", "pk")
		)
		for appointment in appointments:
			recipient_ids = set(
				EmisorMember.objects.filter(
					emisor_id=appointment.emisor_id,
					role="OWNER",
				).values_list("user_id", flat=True)
			)
			if (
				appointment.performed_by_id
				and appointment.performed_by.emisor_id == appointment.emisor_id
			):
				recipient_ids.add(appointment.performed_by.user_id)
			if not recipient_ids:
				continue

			subscriptions = PushSubscription.objects.filter(
				user_id__in=recipient_ids,
				**{preference_field: True},
			)
			for subscription in subscriptions:
				stats["considered"] += 1
				delivery = _claim_delivery(
					appointment,
					subscription,
					reminder_type,
					now,
				)
				if delivery is None:
					continue

				local_date = timezone.localtime(appointment.date)
				title = (
					"Cita mañana"
					if reminder_type == "DAY_BEFORE"
					else "Cita en 30 minutos"
				)
				payload = {
					"title": title,
					"body": (
						f"{appointment.dog.name} · "
						f"{appointment.get_service_type_display()} · "
						f"{local_date:%d/%m a las %H:%M}"
					),
					"url": reverse("appointments"),
					"tag": f"appointment-{appointment.pk}-{reminder_type.lower()}",
				}
				try:
					webpush(
						subscription_info={
							"endpoint": subscription.endpoint,
							"keys": {
								"p256dh": subscription.p256dh,
								"auth": subscription.auth,
							},
						},
						data=json.dumps(payload, ensure_ascii=False),
						vapid_private_key=settings.WEB_PUSH_VAPID_PRIVATE_KEY,
						vapid_claims={"sub": settings.WEB_PUSH_VAPID_SUBJECT},
						ttl=max(
							60,
							int((appointment.date - now).total_seconds()),
						),
						timeout=10,
					)
				except WebPushException as error:
					status_code = error.status_code
					_mark_delivery_failed(delivery, status_code)
					stats["failed"] += 1
					if status_code in (404, 410):
						subscription.delete()
						stats["stale_subscriptions"] += 1
					logger.warning(
						"Appointment push failed: reminder=%s status=%s",
						reminder_type,
						status_code or "unknown",
					)
				else:
					delivery.status = "SENT"
					delivery.sent_at = now
					delivery.locked_until = None
					delivery.last_error = ""
					delivery.save(
						update_fields=("status", "sent_at", "locked_until", "last_error")
					)
					stats["sent"] += 1
	return stats


def _claim_delivery(appointment, subscription, reminder_type, now):
	with transaction.atomic():
		delivery, _ = AppointmentReminderDelivery.objects.get_or_create(
			appointment=appointment,
			subscription=subscription,
			reminder_type=reminder_type,
			appointment_date=appointment.date,
		)
		delivery = AppointmentReminderDelivery.objects.select_for_update().get(
			pk=delivery.pk,
		)
		if delivery.status in ("SENT", "FAILED"):
			return None
		if (
			delivery.status == "SENDING"
			and delivery.locked_until
			and delivery.locked_until > now
		):
			return None
		if delivery.attempts >= MAX_DELIVERY_ATTEMPTS:
			delivery.status = "FAILED"
			delivery.locked_until = None
			delivery.last_error = "Maximum delivery attempts reached."
			delivery.save(update_fields=("status", "locked_until", "last_error"))
			return None
		delivery.status = "SENDING"
		delivery.attempts += 1
		delivery.locked_until = now + DELIVERY_LEASE
		delivery.last_error = ""
		delivery.save(
			update_fields=("status", "attempts", "locked_until", "last_error")
		)
	return delivery


def _mark_delivery_failed(delivery, status_code):
	permanent_failure = status_code in (404, 410)
	delivery.status = (
		"FAILED"
		if permanent_failure or delivery.attempts >= MAX_DELIVERY_ATTEMPTS
		else "PENDING"
	)
	delivery.locked_until = None
	delivery.last_error = (
		f"Push service returned HTTP {status_code}."
		if status_code
		else "Push service request failed."
	)
	delivery.save(update_fields=("status", "locked_until", "last_error"))
