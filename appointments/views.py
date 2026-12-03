import json
import secrets
from datetime import timedelta
from smtplib import SMTPException
from urllib.parse import urlsplit

import httpx
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from clients.forms import createNewContactForm
from clients.models import Contacts
from dogs.forms import createNewDogForm
from dogs.models import Breed, Dog
from invoicing.models import emisor_for_user
from invoicing.services.invoices import (
	InvoicingError,
	InvoiceEmailError,
	email_invoice,
	invoice_for_service,
	send_invoice,
)
from historial.models import ServiceHistory
from .forms import AppointmentForm
from .models import Appointment, AppointmentAuditEvent, PushSubscription
from .reminders import (
	dispatch_due_appointment_email_reminders,
	dispatch_due_appointment_reminders,
	get_appointment_email_confirmation,
	push_is_configured,
)

CALENDAR_APPOINTMENT_DURATION = timedelta(minutes=90)
SERVICE_CLASS_NAMES = {
	"BAÑO": "service-bano",
	"COMPLETO": "service-completo",
}


@login_required
def appointments(request):
	emisor = emisor_for_user(request.user)
	if emisor is None:
		raise Http404("La cuenta no tiene ningún negocio asignado.")
	appointment_id = request.POST.get("appointment_id") if request.method == "POST" else None
	quick_status = request.POST.get("quick_status") if request.method == "POST" else None
	if quick_status:
		if quick_status not in {"PENDING", "CONFIRMED", "CANCELLED"}:
			raise Http404("Estado de cita no válido.")
		appointment = get_object_or_404(Appointment, pk=appointment_id, emisor=emisor)
		appointment.status = quick_status
		if quick_status == "CANCELLED":
			appointment.discounts = []
		appointment.save(
			actor=request.user if request.user.is_authenticated else None,
		)
		return redirect("appointments")

	dog_registration = (
		request.method == "POST"
		and request.POST.get("dog_registration") == "1"
	)
	dog_form = createNewDogForm(
		request.POST if dog_registration else None,
		emisor=emisor,
	)
	contact_form = createNewContactForm()
	if dog_registration and dog_form.is_valid():
		with transaction.atomic():
			dog = Dog(emisor=emisor)
			dog.name = dog_form.cleaned_data["name"]
			dog.breed = Breed.get_or_create_by_name(dog_form.cleaned_data["breed"])
			dog.color = dog_form.cleaned_data["color"]
			dog.sex = dog_form.cleaned_data["sex"]
			dog.coat_type = dog_form.cleaned_data["coat_type"]
			dog.dog_notes = dog_form.cleaned_data["dog_notes"]
			dog.dog_issues = dog_form.cleaned_data["dog_issues"]
			dog.save()
			dog.owners.set(dog_form.cleaned_data["owners"])

			if dog_form.cleaned_data["new_owner_name"]:
				new_owner = Contacts.objects.create(
					emisor=emisor,
					name=dog_form.cleaned_data["new_owner_name"],
					phone=dog_form.cleaned_data["new_owner_phone"],
				)
				dog.owners.add(new_owner)

			if not dog.owners.exists():
				dog.is_active = False
				dog.save(update_fields=["is_active"])

		appointments_url = reverse("appointments")
		if dog.is_active:
			appointments_url = f"{appointments_url}?dog_id={dog.pk}"
		return redirect(appointments_url)

	selected_dog = None
	if request.method == "GET" and request.GET.get("dog_id"):
		selected_dog = get_object_or_404(
			Dog,
			pk=request.GET["dog_id"],
			is_active=True,
			emisor=emisor,
		)
	instance = (
		get_object_or_404(Appointment, pk=appointment_id, emisor=emisor)
		if appointment_id
		else None
	)
	form = AppointmentForm(
		request.POST if request.method == "POST" and not dog_registration else None,
		instance=instance,
		initial={"dog": selected_dog.pk} if selected_dog else None,
		emisor=emisor,
		user=request.user,
	)
	if request.method == "POST" and form.is_valid():
		appointment = form.save(commit=False)
		if instance is None:
			appointment.status = "PENDING"
		ticket_delivery = ""
		recipient_contact = None
		if appointment.status == "COMPLETED":
			ticket_delivery = request.POST.get("ticket_delivery", "")
			if ticket_delivery not in {"PHYSICAL", "DIGITAL"}:
				form.add_error(None, "Selecciona si el ticket será físico o digital.")
			elif ticket_delivery == "DIGITAL":
				recipient_contact_id = request.POST.get("recipient_contact_id", "")
				if recipient_contact_id.isdigit():
					recipient_contact = Contacts.objects.filter(
						emisor=emisor,
						dogs=appointment.dog,
						email__gt="",
						pk=int(recipient_contact_id),
					).first()
				if recipient_contact is None:
					form.add_error(
						None,
						"Selecciona un contacto responsable con correo electrónico.",
					)

		if not form.errors:
			completed_appointment_id = appointment.pk
			appointment.save(
				actor=request.user if request.user.is_authenticated else None,
			)
			if appointment.status == "COMPLETED":
				return _deliver_completed_appointment_ticket(
					request,
					completed_appointment_id,
					emisor,
					ticket_delivery,
					recipient_contact,
				)
			return redirect("appointments")

	appointments = (
		Appointment.objects.filter(dog__is_active=True, emisor=emisor)
		.select_related("dog", "performed_by__user")
		.prefetch_related(
			Prefetch(
				"dog__owners",
				queryset=Contacts.objects.filter(is_active=True),
			)
		)
		.order_by("date")
	)
	service_labels = dict(Appointment.SERVICES_CHOICES)
	status_labels = dict(Appointment.STATUS_CHOICES)
	calendar_events = []
	status_counts = {status: 0 for status, _ in Appointment.STATUS_CHOICES}

	for appointment in appointments:
		start = timezone.localtime(appointment.date)
		owners = [
			{
				"name": owner.name,
				"phone": owner.phone,
				"descartable": owner.descartable,
			}
			for owner in appointment.dog.owners.all()
		]
		ticket_recipients = [
			{"id": owner.pk, "name": owner.name, "email": owner.email}
			for owner in appointment.dog.owners.all()
			if owner.email
		]
		performer_name = appointment.performer_display_name()
		owner_names = [owner["name"] for owner in owners]
		service = service_labels.get(appointment.service_type, appointment.service_type)
		calendar_events.append({
			"id": str(appointment.pk),
			"title": f"{service} · {appointment.dog.name}",
			"start": start.isoformat(),
			"end": (start + CALENDAR_APPOINTMENT_DURATION).isoformat(),
			"classNames": [
				f"status-{appointment.status.lower()}",
				SERVICE_CLASS_NAMES.get(appointment.service_type, "service-otro"),
			],
			"extendedProps": {
				"dogId": appointment.dog_id,
				"service": service,
				"serviceType": appointment.service_type,
				"dog": appointment.dog.name,
				"dogLabel": (
					f"{appointment.dog.name} · {', '.join(owner_names)}"
					if owner_names else f"{appointment.dog.name} · Sin responsable"
				),
				"owners": owners,
				"ticketRecipients": ticket_recipients,
				"status": appointment.status,
				"statusLabel": status_labels.get(appointment.status, appointment.status),
				"paymentMethod": appointment.payment_method,
				"price": f"€{appointment.price:.2f}",
				"priceValue": str(appointment.price),
				"taxRate": str(appointment.tax_rate),
				"dateInput": start.strftime("%Y-%m-%dT%H:%M"),
				"discounts": appointment.discounts,
				"notes": appointment.notes,
				"performedById": appointment.performed_by_id,
				"performedBy": performer_name,
			},
		})
		status_counts[appointment.status] = status_counts.get(appointment.status, 0) + 1

	return render(request, "appointments/appointments.html", {
		"calendar_events": calendar_events,
		"appointment_count": len(calendar_events),
		"status_counts": status_counts,
		"appointment_form": form,
		"dog_form": dog_form,
		"contact_form": contact_form,
		"appointment_id": instance.pk if instance else appointment_id or "",
		"original_status": (
			request.POST.get("original_status", instance.status if instance else "PENDING")
		),
		"tax_rate": str(instance.tax_rate if instance else "21.00"),
		"calendar_timezone": timezone.get_current_timezone_name(),
		"open_create_dialog": selected_dog is not None,
		"open_dog_dialog": dog_registration and dog_form.errors,
		"ticket_delivery": request.POST.get("ticket_delivery", ""),
		"ticket_recipient_contact_id": request.POST.get(
			"recipient_contact_id",
			"",
		),
	})


def _deliver_completed_appointment_ticket(
	request,
	appointment_id,
	emisor,
	ticket_delivery,
	recipient_contact,
):
	event = AppointmentAuditEvent.objects.filter(
		appointment_id=appointment_id,
		action="COMPLETED",
	).first()
	history_id = (
		event.changes.get("history_id", {}).get("after")
		if event
		else None
	)
	if history_id is None:
		raise RuntimeError("No se encontró el histórico del servicio cobrado.")
	service = get_object_or_404(ServiceHistory, pk=history_id, emisor=emisor)

	try:
		invoice = invoice_for_service(service, emisor)
	except InvoicingError as error:
		messages.error(
			request,
			f"El servicio se cobró, pero no se pudo generar la factura: {error}",
		)
		return redirect("service_history_detail", public_id=service.public_id)

	try:
		send_invoice(invoice)
	except InvoicingError as error:
		messages.error(
			request,
			f"No se pudo registrar la factura en VeriFactu: {error}",
		)

	if ticket_delivery == "PHYSICAL":
		return redirect(
			f"{reverse('invoice_ticket', args=[service.public_id])}?print=1"
		)

	if recipient_contact is None:
		raise RuntimeError("Falta el contacto de destino del ticket digital.")
	try:
		email_invoice(invoice, recipient_contact)
	except (InvoiceEmailError, httpx.HTTPError, SMTPException, OSError) as error:
		messages.error(
			request,
			f"El cobro se guardó, pero no se pudo enviar el ticket: {error}",
		)
	else:
		messages.success(
			request,
			f"Ticket digital enviado a {recipient_contact.email}.",
		)
	return redirect("service_history_detail", public_id=service.public_id)


@login_required
def notification_settings(request):
	return render(
		request,
		"appointments/notification_settings.html",
		{
			"push_enabled": (
				push_is_configured()
				and bool(settings.APPOINTMENT_REMINDER_CRON_SECRET)
			),
			"vapid_public_key": settings.WEB_PUSH_VAPID_PUBLIC_KEY,
		},
	)


@require_http_methods(["GET", "POST"])
def appointment_email_confirmation(request, token):
	if request.method == "POST":
		with transaction.atomic():
			appointment, _contact = get_appointment_email_confirmation(
				token,
				lock=True,
			)
			if appointment is None or appointment.status not in {"PENDING", "CONFIRMED"}:
				return render(
					request,
					"appointments/appointment_email_confirmation.html",
					{"confirmation_invalid": True},
					status=410,
				)
			if appointment.status == "PENDING":
				appointment.status = "CONFIRMED"
				appointment.save(actor=None, update_fields=["status"])
		return redirect("appointment_email_confirmation", token=token)

	appointment, _contact = get_appointment_email_confirmation(token)
	if appointment is None or appointment.status not in {"PENDING", "CONFIRMED"}:
		return render(
			request,
			"appointments/appointment_email_confirmation.html",
			{"confirmation_invalid": True},
			status=410,
		)
	return render(
		request,
		"appointments/appointment_email_confirmation.html",
		{
			"appointment": appointment,
			"already_confirmed": appointment.status == "CONFIRMED",
		},
	)


@login_required
@require_POST
def push_subscription_api(request):
	if len(request.body) > 10_000:
		return JsonResponse({"error": "La solicitud es demasiado grande."}, status=413)
	try:
		data = json.loads(request.body)
	except (json.JSONDecodeError, UnicodeDecodeError):
		return JsonResponse({"error": "El formato JSON no es válido."}, status=400)
	if not isinstance(data, dict):
		return JsonResponse({"error": "El cuerpo de la solicitud no es válido."}, status=400)

	action = data.get("action")
	endpoint = data.get("endpoint")
	if action == "status":
		subscription = PushSubscription.objects.filter(
			user=request.user,
			endpoint=endpoint,
		).first()
		if subscription is None:
			return JsonResponse({"subscribed": False})
		return JsonResponse({
			"subscribed": True,
			"remind_day_before": subscription.remind_day_before,
			"remind_half_hour": subscription.remind_half_hour,
		})

	if action == "unsubscribe":
		PushSubscription.objects.filter(
			user=request.user,
			endpoint=endpoint,
		).delete()
		return JsonResponse({"subscribed": False})

	if action != "subscribe":
		return JsonResponse({"error": "La acción no es válida."}, status=400)
	if not (
		push_is_configured()
		and settings.APPOINTMENT_REMINDER_CRON_SECRET
	):
		return JsonResponse(
			{"error": "Las notificaciones push todavía no están configuradas."},
			status=503,
		)

	subscription_data = data.get("subscription")
	if not isinstance(subscription_data, dict):
		return JsonResponse({"error": "La suscripción no es válida."}, status=400)
	endpoint = subscription_data.get("endpoint")
	keys = subscription_data.get("keys")
	if (
		not _is_supported_push_endpoint(endpoint)
		or not isinstance(keys, dict)
		or not _is_valid_push_key(keys.get("p256dh"), minimum_length=80)
		or not _is_valid_push_key(keys.get("auth"), minimum_length=16)
	):
		return JsonResponse(
			{"error": "La suscripción push del navegador no es válida."},
			status=400,
		)

	remind_day_before = data.get("remind_day_before")
	remind_half_hour = data.get("remind_half_hour")
	if type(remind_day_before) is not bool or type(remind_half_hour) is not bool:
		return JsonResponse(
			{"error": "Selecciona preferencias válidas para los recordatorios."},
			status=400,
		)

	PushSubscription.objects.update_or_create(
		endpoint=endpoint,
		defaults={
			"user": request.user,
			"p256dh": keys["p256dh"],
			"auth": keys["auth"],
			"remind_day_before": remind_day_before,
			"remind_half_hour": remind_half_hour,
		},
	)
	return JsonResponse({"subscribed": True})


@require_GET
def dispatch_appointment_reminders(request):
	secret = settings.APPOINTMENT_REMINDER_CRON_SECRET
	if not secret:
		return JsonResponse(
			{"error": "El envío programado de recordatorios no está configurado."},
			status=503,
		)
	if not secrets.compare_digest(
		request.headers.get("Authorization", ""),
		f"Bearer {secret}",
	):
		return JsonResponse({"error": "No autorizado."}, status=403)
	push_configured = push_is_configured()
	email_stats = dispatch_due_appointment_email_reminders(request)
	if not push_configured and not email_stats["configured"]:
		return JsonResponse(
			{"error": "Configura Web Push o un servicio de correo para los recordatorios."},
			status=503,
		)
	push_stats = (
		dispatch_due_appointment_reminders()
		if push_configured
		else {
			"considered": 0,
			"sent": 0,
			"failed": 0,
			"stale_subscriptions": 0,
		}
	)
	return JsonResponse({
		**push_stats,
		"email_considered": email_stats["considered"],
		"email_sent": email_stats["sent"],
		"email_failed": email_stats["failed"],
		"email_configured": email_stats["configured"],
	})


def _is_supported_push_endpoint(endpoint):
	if not isinstance(endpoint, str) or len(endpoint) > 2048:
		return False
	try:
		parsed = urlsplit(endpoint)
		port = parsed.port
	except ValueError:
		return False
	return (
		parsed.scheme == "https"
		and parsed.hostname in {
			"fcm.googleapis.com",
			"web.push.apple.com",
			"updates.push.services.mozilla.com",
		}
		and port in (None, 443)
		and bool(parsed.path)
		and parsed.username is None
		and parsed.password is None
	)


def _is_valid_push_key(value, minimum_length):
	return (
		isinstance(value, str)
		and value.isascii()
		and minimum_length <= len(value) <= 200
		and all(character.isalnum() or character in "-_" for character in value)
	)
