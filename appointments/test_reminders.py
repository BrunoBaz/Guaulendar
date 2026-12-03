import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from clients.models import Contacts
from dogs.models import Dog
from invoicing.models import Emisor, EmisorMember

from .models import (
	Appointment,
	AppointmentAuditEvent,
	AppointmentEmailReminderDelivery,
	AppointmentReminderDelivery,
	PushSubscription,
)
from .reminders import (
	appointment_confirmation_token,
	dispatch_due_appointment_email_reminders,
	dispatch_due_appointment_reminders,
)


@override_settings(
	WEB_PUSH_VAPID_PUBLIC_KEY="public-key",
	WEB_PUSH_VAPID_PRIVATE_KEY="private-key",
	WEB_PUSH_VAPID_SUBJECT="mailto:push@example.com",
	APPOINTMENT_REMINDER_CRON_SECRET="cron-secret",
)
class PushSubscriptionApiTests(TestCase):
	def setUp(self):
		self.emisor = Emisor.objects.create(name="Peluquería Guau", nif="B23456789")
		self.user = get_user_model().objects.create_user(
			username="owner",
			password="clave",
		)
		EmisorMember.objects.create(emisor=self.emisor, user=self.user, role="OWNER")
		self.client.force_login(self.user)
		self.api_url = reverse("push_subscription_api")
		self.endpoint = "https://fcm.googleapis.com/fcm/send/device-token"
		self.subscription_data = {
			"endpoint": self.endpoint,
			"keys": {
				"p256dh": "A" * 87,
				"auth": "B" * 22,
			},
		}

	def post_json(self, payload):
		return self.client.post(
			self.api_url,
			json.dumps(payload),
			content_type="application/json",
		)

	def test_device_can_subscribe_and_save_independent_reminder_preferences(self):
		response = self.post_json({
			"action": "subscribe",
			"subscription": self.subscription_data,
			"remind_day_before": True,
			"remind_half_hour": False,
		})

		self.assertEqual(response.status_code, 200)
		subscription = PushSubscription.objects.get(endpoint=self.endpoint)
		self.assertEqual(subscription.user, self.user)
		self.assertTrue(subscription.remind_day_before)
		self.assertFalse(subscription.remind_half_hour)
		self.assertEqual(
			self.post_json({"action": "status", "endpoint": self.endpoint}).json(),
			{
				"subscribed": True,
				"remind_day_before": True,
				"remind_half_hour": False,
			},
		)

	def test_subscription_rejects_non_push_endpoints(self):
		payload = {
			"action": "subscribe",
			"subscription": {
				**self.subscription_data,
				"endpoint": "https://127.0.0.1/admin",
			},
			"remind_day_before": True,
			"remind_half_hour": True,
		}

		response = self.post_json(payload)

		self.assertEqual(response.status_code, 400)
		self.assertEqual(PushSubscription.objects.count(), 0)

	def test_device_can_unsubscribe_without_affecting_another_account(self):
		other_user = get_user_model().objects.create_user(
			username="other",
			password="clave",
		)
		subscription = PushSubscription.objects.create(
			user=other_user,
			endpoint=self.endpoint,
			p256dh="A" * 87,
			auth="B" * 22,
		)

		response = self.post_json({
			"action": "unsubscribe",
			"endpoint": self.endpoint,
		})

		self.assertEqual(response.status_code, 200)
		self.assertTrue(PushSubscription.objects.filter(pk=subscription.pk).exists())

	def test_subscription_requires_a_logged_in_user(self):
		self.client.logout()

		response = self.post_json({
			"action": "subscribe",
			"subscription": self.subscription_data,
			"remind_day_before": True,
			"remind_half_hour": True,
		})

		self.assertEqual(response.status_code, 302)
		self.assertEqual(PushSubscription.objects.count(), 0)

	def test_notification_settings_page_offers_per_device_reminders(self):
		response = self.client.get(reverse("notification_settings"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Un día antes")
		self.assertContains(response, "Media hora antes")
		self.assertContains(response, "Activar notificaciones")


@override_settings(
	WEB_PUSH_VAPID_PUBLIC_KEY="public-key",
	WEB_PUSH_VAPID_PRIVATE_KEY="private-key",
	WEB_PUSH_VAPID_SUBJECT="mailto:push@example.com",
	APPOINTMENT_REMINDER_CRON_SECRET="cron-secret",
)
class AppointmentReminderCronEndpointTests(TestCase):
	def setUp(self):
		self.url = reverse("dispatch_appointment_reminders")

	def test_cron_endpoint_rejects_missing_or_incorrect_secret(self):
		self.assertEqual(self.client.get(self.url).status_code, 403)
		self.assertEqual(
			self.client.get(
				self.url,
				HTTP_AUTHORIZATION="Bearer incorrect",
			).status_code,
			403,
		)

	def test_cron_endpoint_dispatches_due_reminders_with_valid_secret(self):
		with patch(
			"appointments.views.dispatch_due_appointment_reminders",
			return_value={
				"considered": 1,
				"sent": 1,
				"failed": 0,
				"stale_subscriptions": 0,
			},
		) as dispatch:
			response = self.client.get(
				self.url,
				HTTP_AUTHORIZATION="Bearer cron-secret",
			)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["sent"], 1)
		dispatch.assert_called_once_with()

	@override_settings(
		WEB_PUSH_VAPID_PUBLIC_KEY="",
		WEB_PUSH_VAPID_PRIVATE_KEY="",
		MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
	)
	def test_email_reminders_run_without_web_push_keys(self):
		with (
			patch("appointments.views.dispatch_due_appointment_reminders") as push_dispatch,
			patch(
				"appointments.views.dispatch_due_appointment_email_reminders",
				return_value={
					"considered": 1,
					"sent": 1,
					"failed": 0,
					"configured": True,
				},
			) as email_dispatch,
		):
			response = self.client.get(
				self.url,
				HTTP_AUTHORIZATION="Bearer cron-secret",
			)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["email_sent"], 1)
		push_dispatch.assert_not_called()
		email_dispatch.assert_called_once()


@override_settings(
	WEB_PUSH_VAPID_PUBLIC_KEY="public-key",
	WEB_PUSH_VAPID_PRIVATE_KEY="private-key",
	WEB_PUSH_VAPID_SUBJECT="mailto:push@example.com",
)
class AppointmentReminderDispatchTests(TestCase):
	def setUp(self):
		self.emisor = Emisor.objects.create(name="Peluquería Guau", nif="B34567890")
		self.owner = get_user_model().objects.create_user(
			username="owner",
			password="clave",
		)
		EmisorMember.objects.create(emisor=self.emisor, user=self.owner, role="OWNER")
		self.employee = get_user_model().objects.create_user(
			username="employee",
			password="clave",
		)
		self.employee_membership = EmisorMember.objects.create(
			emisor=self.emisor,
			user=self.employee,
			role="STAFF",
		)
		self.other_employee = get_user_model().objects.create_user(
			username="other-employee",
			password="clave",
		)
		EmisorMember.objects.create(
			emisor=self.emisor,
			user=self.other_employee,
			role="STAFF",
		)
		self.dog = Dog.objects.create(name="Luna", emisor=self.emisor)

	def create_subscription(self, user, endpoint, **preferences):
		return PushSubscription.objects.create(
			user=user,
			endpoint=f"https://fcm.googleapis.com/fcm/send/{endpoint}",
			p256dh="A" * 87,
			auth="B" * 22,
			**preferences,
		)

	def test_dispatch_sends_once_to_owner_and_assignee_for_each_enabled_offset(self):
		now = timezone.now().replace(second=0, microsecond=0)
		appointment = Appointment.objects.create(
			dog=self.dog,
			date=now + timedelta(minutes=30),
			status="CONFIRMED",
			performed_by=self.employee_membership,
		)
		self.create_subscription(self.owner, "owner")
		self.create_subscription(self.employee, "employee")
		self.create_subscription(self.other_employee, "not-assigned")

		with patch("appointments.reminders.webpush") as send_push:
			first_run = dispatch_due_appointment_reminders(now)
			second_run = dispatch_due_appointment_reminders(now + timedelta(minutes=1))

		self.assertEqual(first_run, {
			"considered": 2,
			"sent": 2,
			"failed": 0,
			"stale_subscriptions": 0,
		})
		self.assertEqual(second_run["sent"], 0)
		self.assertEqual(send_push.call_count, 2)
		self.assertEqual(
			AppointmentReminderDelivery.objects.filter(
				appointment=appointment,
				reminder_type="HALF_HOUR",
				status="SENT",
			).count(),
			2,
		)
		self.assertEqual(
			{json.loads(call.kwargs["data"])["title"] for call in send_push.call_args_list},
			{"Cita en 30 minutos"},
		)

	def test_day_before_preference_only_sends_the_day_before_reminder(self):
		now = timezone.now().replace(second=0, microsecond=0)
		appointment = Appointment.objects.create(
			dog=self.dog,
			date=now + timedelta(days=1),
			performed_by=self.employee_membership,
		)
		self.create_subscription(
			self.owner,
			"owner",
			remind_day_before=True,
			remind_half_hour=False,
		)
		self.create_subscription(
			self.employee,
			"employee",
			remind_day_before=False,
			remind_half_hour=True,
		)

		with patch("appointments.reminders.webpush") as send_push:
			stats = dispatch_due_appointment_reminders(now)

		self.assertEqual(stats["sent"], 1)
		self.assertEqual(send_push.call_count, 1)
		self.assertEqual(
			json.loads(send_push.call_args.kwargs["data"])["title"],
			"Cita mañana",
		)
		self.assertEqual(
			AppointmentReminderDelivery.objects.filter(
				appointment=appointment,
				reminder_type="DAY_BEFORE",
			).count(),
			1,
		)


@override_settings(
	ALLOWED_HOSTS=["example.com", "testserver"],
	MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
)
class AppointmentEmailReminderTests(TestCase):
	def setUp(self):
		self.emisor = Emisor.objects.create(name="Peluquería Guau", nif="B45678901")
		self.dog = Dog.objects.create(name="Luna", emisor=self.emisor)
		self.contact = Contacts.objects.create(
			name="Ana Ruiz",
			phone="555-0101",
			email="ana@example.com",
			emisor=self.emisor,
		)
		self.contact.dogs.add(self.dog)
		self.now = timezone.now().replace(second=0, microsecond=0)
		self.appointment = Appointment.objects.create(
			dog=self.dog,
			date=self.now + timedelta(days=1, minutes=-5),
			service_type="BAÑO",
			status="PENDING",
		)
		self.request = RequestFactory().get(
			"/",
			secure=True,
			HTTP_HOST="example.com",
		)

	def test_reminder_email_is_sent_once_and_contains_confirmation_link(self):
		first_run = dispatch_due_appointment_email_reminders(
			self.request,
			self.now,
		)
		second_run = dispatch_due_appointment_email_reminders(
			self.request,
			self.now + timedelta(minutes=1),
		)

		self.assertEqual(first_run["sent"], 1)
		self.assertEqual(second_run["sent"], 0)
		self.assertEqual(len(mail.outbox), 1)
		self.assertEqual(mail.outbox[0].to, [self.contact.email])
		self.assertIn("Recordatorio de cita", mail.outbox[0].subject)
		html = mail.outbox[0].alternatives[0][0]
		match = re.search(r'href="([^"]+)"', html)
		self.assertIsNotNone(match)
		self.assertIn("Revisar y confirmar cita", html)
		self.assertEqual(
			AppointmentEmailReminderDelivery.objects.filter(
				appointment=self.appointment,
				contact=self.contact,
				status="SENT",
			).count(),
			1,
		)

		confirmation_url = urlsplit(match.group(1))
		path = confirmation_url.path
		get_response = self.client.get(path)
		self.assertEqual(get_response.status_code, 200)
		self.assertContains(get_response, "Aceptar y confirmar cita")
		self.appointment.refresh_from_db()
		self.assertEqual(self.appointment.status, "PENDING")

		response = self.client.post(path, follow=True)

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Esta cita ya estaba confirmada")
		self.appointment.refresh_from_db()
		self.assertEqual(self.appointment.status, "CONFIRMED")
		event = AppointmentAuditEvent.objects.filter(
			appointment_id=self.appointment.pk,
		).latest("changed_at")
		self.assertEqual(event.action, "UPDATED")
		self.assertEqual(event.changes["status"]["after"], "CONFIRMED")

	def test_confirmation_link_stops_working_when_appointment_changes(self):
		token = appointment_confirmation_token(self.appointment, self.contact)
		self.appointment.date += timedelta(minutes=30)
		self.appointment.save(update_fields=["date"])

		response = self.client.get(
			reverse("appointment_email_confirmation", args=[token])
		)

		self.assertEqual(response.status_code, 410)

	def test_confirmed_appointment_reminder_does_not_offer_an_acceptance_link(self):
		self.appointment.status = "CONFIRMED"
		self.appointment.save(update_fields=["status"])

		stats = dispatch_due_appointment_email_reminders(
			self.request,
			self.now,
		)

		self.assertEqual(stats["sent"], 1)
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn("La cita ya está confirmada", mail.outbox[0].body)
		html = mail.outbox[0].alternatives[0][0]
		self.assertNotIn("appointment_email_confirmation", html)
