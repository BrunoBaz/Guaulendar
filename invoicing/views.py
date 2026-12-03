from smtplib import SMTPException

import httpx
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from clients.models import Contacts
from historial.models import ServiceHistory

from .forms import EmployeeInvitationForm
from .models import EmployeeInvitation, EmisorMember, Invoice, emisor_for_user
from .services.employee_invitations import (
    InvitationEmailDeliveryError,
    issue_employee_invitation,
    send_employee_invitation_email,
)
from .services.invoices import (
    InvoicingError,
    InvoiceEmailError,
    email_invoice,
    invoice_for_service,
    refresh_invoice,
    send_invoice,
)


@login_required
@require_POST
def invoice_service(request, public_id):
    """Factura el servicio del histórico o consulta el estado de su registro en la AEAT."""
    emisor = emisor_for_user(request.user)
    if emisor is None:
        raise Http404("La cuenta no tiene ningún negocio asignado.")
    service = get_object_or_404(
        ServiceHistory.objects.select_related("dog"),
        public_id=public_id,
        emisor=emisor,
    )
    detail = redirect("service_history_detail", public_id=service.public_id)

    if request.POST.get("invoice_action") == "email":
        invoice = get_object_or_404(Invoice, service_history=service, emisor=emisor)
        contact = get_object_or_404(
            Contacts.objects.filter(
                emisor=emisor,
                dogs=service.dog,
                email__gt="",
            ),
            pk=request.POST.get("recipient_contact_id"),
        )
        try:
            email_invoice(invoice, contact)
        except (InvoiceEmailError, httpx.HTTPError, SMTPException, OSError) as error:
            messages.error(request, f"No se pudo enviar la factura por correo: {error}")
        else:
            messages.success(request, f"Factura enviada a {contact.email}.")
        return detail

    if request.POST.get("invoice_action") == "refresh":
        invoice = getattr(service, "invoice", None)
        if invoice is None:
            messages.error(request, "Este servicio todavía no tiene factura.")
            return detail
        try:
            record = refresh_invoice(invoice)
        except InvoicingError as error:
            messages.error(request, f"No se pudo consultar el estado: {error}")
        else:
            messages.success(request, f"Estado en la AEAT: {record.get_estado_display()}.")
        return detail

    try:
        invoice = invoice_for_service(service, emisor)
        send_invoice(invoice)
    except InvoicingError as error:
        messages.error(request, f"No se pudo facturar: {error}")
    else:
        messages.success(request, f"Factura {invoice.number} enviada a la AEAT.")
    return detail


@login_required
def invoice_ticket(request, public_id):
    emisor = emisor_for_user(request.user)
    if emisor is None:
        raise Http404("La cuenta no tiene ningún negocio asignado.")
    invoice = get_object_or_404(
        Invoice.objects.select_related(
            "emisor",
            "service_history__dog",
            "verifactu",
        ).prefetch_related("lines"),
        emisor=emisor,
        service_history__public_id=public_id,
    )
    return render(
        request,
        "invoicing/invoice_ticket.html",
        {
            "invoice": invoice,
            "service": invoice.service_history,
            "auto_print": request.GET.get("print") == "1",
        },
    )


@login_required
def employees(request):
    membership = (
        EmisorMember.objects.filter(user=request.user, emisor__is_active=True)
        .select_related("emisor")
        .order_by("emisor_id")
        .first()
    )
    if membership is None:
        raise Http404("La cuenta no tiene ningún negocio asignado.")
    if membership.role != "OWNER":
        raise PermissionDenied
    emisor = membership.emisor

    form = EmployeeInvitationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        User = get_user_model()
        existing_user = (
            User.objects.filter(username__iexact=email).first()
            or User.objects.filter(email__iexact=email).order_by("pk").first()
        )
        if existing_user and EmisorMember.objects.filter(
            emisor=emisor,
            user=existing_user,
        ).exists():
            form.add_error("email", "Esta persona ya pertenece a esta empresa.")
        else:
            try:
                with transaction.atomic():
                    invitation, token = issue_employee_invitation(
                        emisor=emisor,
                        email=email,
                        invited_by=request.user,
                    )
                    send_employee_invitation_email(
                        request,
                        invitation,
                        token,
                    )
            except (
                InvitationEmailDeliveryError,
                httpx.HTTPError,
                SMTPException,
                OSError,
            ) as error:
                form.add_error(
                    None,
                    f"No se pudo enviar el correo de invitación: {error}",
                )
            else:
                messages.success(
                    request,
                    f"Invitación enviada a {email}. El enlace caduca en 7 días.",
                )
                return redirect("employees")

    return render(
        request,
        "invoicing/employees.html",
        {
            "form": form,
            "employees": (
                EmisorMember.objects.filter(emisor=emisor, role="STAFF")
                .select_related("user")
                .order_by("user__email", "user__username")
            ),
            "invitations": EmployeeInvitation.objects.filter(
                emisor=emisor,
                accepted_at__isnull=True,
            ),
            "emisor": emisor,
        },
    )
