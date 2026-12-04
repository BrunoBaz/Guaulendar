import json
import logging
from smtplib import SMTPException
from datetime import timedelta

import httpx
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core import signing
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.console import EmailBackend as ConsoleEmailBackend
from django.db import transaction
from django.db.models import Prefetch
from django.template.loader import render_to_string
from django.utils import timezone
from django.urls import reverse
from py_vapid import Vapid, VapidException
from pywebpush import WebPushException, webpush

from clients.models import Contacts
from invoicing.models import EmisorMember

from .models import (
	Appointment,
	AppointmentEmailReminderDelivery,
	AppointmentReminderDelivery,
	PushSubscription,
)

logger = logging.getLogger(__name__)

REMINDER_WINDOWS = (
	("DAY_BEFORE", timedelta(days=1), "remind_day_before"),
	("HALF_HOUR", timedelta(minutes=30), "remind_half_hour"),
)
REMINDER_GRACE_PERIOD = timedelta(minutes=15)
DELIVERY_LEASE = timedelta(minutes=5)
MAX_DELIVERY_ATTEMPTS = 10
EMAIL_REMINDER_OFFSET = timedelta(days=1)
EMAIL_CONFIRMATION_TOKEN_MAX_AGE = 3 * 24 * 60 * 60
EMAIL_CONFIRMATION_TOKEN_SALT = "appointments.email-confirmation.v1"


class AppointmentEmailReminderError(RuntimeError):
	pass


def push_is_configured():
	if not (
		settings.WEB_PUSH_VAPID_PUBLIC_KEY
		and settings.WEB_PUSH_VAPID_PRIVATE_KEY
		and settings.WEB_PUSH_VAPID_SUBJECT
	):
		return False
	# Reutiliza la validación que pywebpush aplica antes de enviar: la clave
	# privada debe poder deserializarse y el `sub` debe ser un `mailto:` válido.
	# Sin esto, una configuración rota pasaba como válida y fallaba en el envío.
	try:
		Vapid.from_string(settings.WEB_PUSH_VAPID_PRIVATE_KEY).sign(
			{
				"sub": settings.WEB_PUSH_VAPID_SUBJECT,
				"aud": "https://push.example.com",
			}
		)
	except (VapidException, ValueError, TypeError):
		return False
	return True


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
				except Exception as error:
					# Red de seguridad: pywebpush puede lanzar errores de red
					# (requests.exceptions) que no son WebPushException. Sin esto la
					# entrega quedaría bloqueada en SENDING hasta caducar el lease.
					_mark_delivery_failed(
						delivery,
						None,
						detail=f"{type(error).__name__}: {error}",
					)
					stats["failed"] += 1
					logger.exception(
						"Appointment push failed unexpectedly: reminder=%s",
						reminder_type,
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


def dispatch_due_appointment_email_reminders(request, now=None):
	now = now or timezone.now()
	stats = {
		"considered": 0,
		"sent": 0,
		"failed": 0,
		"configured": not isinstance(get_connection(), ConsoleEmailBackend),
	}
	if not stats["configured"]:
		return stats

	appointments = (
		Appointment.objects.filter(
			emisor__is_active=True,
			status__in=("PENDING", "CONFIRMED"),
			date__gte=now + EMAIL_REMINDER_OFFSET - REMINDER_GRACE_PERIOD,
			date__lte=now + EMAIL_REMINDER_OFFSET,
		)
		.select_related("dog", "emisor")
		.prefetch_related(
			Prefetch(
				"dog__owners",
				queryset=Contacts.objects.filter(is_active=True).order_by("pk"),
			)
		)
		.order_by("date", "pk")
	)
	for appointment in appointments:
		seen_emails = set()
		for contact in appointment.dog.owners.all():
			if not contact.is_active:
				continue
			email = contact.email.strip()
			email_key = email.casefold()
			if not email or email_key in seen_emails:
				continue
			seen_emails.add(email_key)
			stats["considered"] += 1
			delivery = _claim_email_delivery(appointment, contact, now)
			if delivery is None:
				continue

			confirmation_url = ""
			if appointment.status == "PENDING":
				token = appointment_confirmation_token(appointment, contact)
				confirmation_url = request.build_absolute_uri(
					reverse("appointment_email_confirmation", args=[token])
				)
			try:
				send_appointment_email_reminder(
					appointment,
					contact,
					confirmation_url,
				)
			except (
				AppointmentEmailReminderError,
				httpx.HTTPError,
				SMTPException,
				OSError,
			) as error:
				delivery.status = (
					"FAILED"
					if delivery.attempts >= MAX_DELIVERY_ATTEMPTS
					else "PENDING"
				)
				delivery.locked_until = None
				delivery.last_error = type(error).__name__
				delivery.save(
					update_fields=("status", "locked_until", "last_error")
				)
				stats["failed"] += 1
				logger.warning(
					"Appointment email reminder failed: error=%s",
					type(error).__name__,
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


def appointment_confirmation_token(appointment, contact):
	return signing.dumps(
		{
			"appointment_id": appointment.pk,
			"contact_id": contact.pk,
			"emisor_id": appointment.emisor_id,
			"appointment_date": appointment.date.isoformat(),
			"email": contact.email.casefold(),
		},
		salt=EMAIL_CONFIRMATION_TOKEN_SALT,
		compress=True,
	)


def get_appointment_email_confirmation(token, lock=False):
	try:
		payload = signing.loads(
			token,
			salt=EMAIL_CONFIRMATION_TOKEN_SALT,
			max_age=EMAIL_CONFIRMATION_TOKEN_MAX_AGE,
		)
	except signing.BadSignature:
		return None, None
	if not isinstance(payload, dict):
		return None, None

	appointment_id = payload.get("appointment_id")
	contact_id = payload.get("contact_id")
	emisor_id = payload.get("emisor_id")
	if any(type(value) is not int for value in (appointment_id, contact_id, emisor_id)):
		return None, None

	appointments = Appointment.objects.select_related("dog", "emisor")
	if lock:
		appointments = appointments.select_for_update()
	appointment = appointments.filter(
		pk=appointment_id,
		emisor_id=emisor_id,
	).first()
	if (
		appointment is None
		or appointment.date.isoformat() != payload.get("appointment_date")
	):
		return None, None

	contact = Contacts.objects.filter(
		pk=contact_id,
		emisor_id=emisor_id,
		dogs=appointment.dog_id,
		is_active=True,
		email__iexact=payload.get("email", ""),
	).first()
	if contact is None:
		return None, None
	return appointment, contact


def send_appointment_email_reminder(appointment, contact, confirmation_url):
	local_date = timezone.localtime(appointment.date).strftime("%d/%m/%Y a las %H:%M")
	context = {
		"business_name": appointment.emisor.trade_name or appointment.emisor.name,
		"dog_name": appointment.dog.name,
		"service_name": appointment.get_service_type_display(),
		"appointment_date": local_date,
		"confirmation_url": confirmation_url,
		"already_confirmed": appointment.status == "CONFIRMED",
	}
	message = EmailMultiAlternatives(
		subject=f"Recordatorio de cita para {appointment.dog.name}",
		body=render_to_string(
			"appointments/email/appointment_reminder.txt",
			context,
		),
		from_email=settings.DEFAULT_FROM_EMAIL,
		to=[contact.email],
	)
	message.attach_alternative(
		render_to_string(
			"appointments/email/appointment_reminder.html",
			context,
		),
		"text/html",
	)
	if message.send(fail_silently=False) != 1:
		raise AppointmentEmailReminderError(
			"El servicio de correo no confirmó el envío."
		)


def _claim_email_delivery(appointment, contact, now):
	with transaction.atomic():
		delivery, _ = AppointmentEmailReminderDelivery.objects.get_or_create(
			appointment=appointment,
			contact=contact,
			appointment_date=appointment.date,
		)
		delivery = AppointmentEmailReminderDelivery.objects.select_for_update().get(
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


def _mark_delivery_failed(delivery, status_code, detail=""):
	permanent_failure = status_code in (404, 410)
	delivery.status = (
		"FAILED"
		if permanent_failure or delivery.attempts >= MAX_DELIVERY_ATTEMPTS
		else "PENDING"
	)
	delivery.locked_until = None
	if detail:
		delivery.last_error = detail[:120]
	elif status_code:
		delivery.last_error = f"Push service returned HTTP {status_code}."
	else:
		delivery.last_error = "Push service request failed."
	delivery.save(update_fields=("status", "locked_until", "last_error"))
