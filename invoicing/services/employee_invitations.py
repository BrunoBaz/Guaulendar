import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from invoicing.models import EmployeeInvitation

INVITATION_LIFETIME = timedelta(days=7)


class InvitationEmailDeliveryError(Exception):
    """El backend de correo no confirmó el envío de la invitación."""


def hash_invitation_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue_employee_invitation(emisor, email, invited_by):
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        invitation, _ = EmployeeInvitation.objects.get_or_create(
            emisor=emisor,
            email=email,
            defaults={
                "token_hash": hash_invitation_token(token),
                "invited_by": invited_by,
                "expires_at": timezone.now() + INVITATION_LIFETIME,
            },
        )
        invitation = EmployeeInvitation.objects.select_for_update().get(
            pk=invitation.pk
        )
        invitation.token_hash = hash_invitation_token(token)
        invitation.invited_by = invited_by
        invitation.expires_at = timezone.now() + INVITATION_LIFETIME
        invitation.accepted_at = None
        invitation.save(
            update_fields=(
                "token_hash",
                "invited_by",
                "expires_at",
                "accepted_at",
                "updated_at",
            )
        )
    return invitation, token


def send_employee_invitation_email(request, invitation, token):
    invitation_url = request.build_absolute_uri(
        reverse("accept_employee_invitation", kwargs={"token": token})
    )
    business_name = invitation.emisor.trade_name or invitation.emisor.name
    inviter_name = (
        invitation.invited_by.get_username()
        if invitation.invited_by_id
        else "La empresa"
    )
    expires_at = timezone.localtime(invitation.expires_at).strftime(
        "%d/%m/%Y a las %H:%M"
    )
    body = (
        f"Hola:\n\n"
        f"{inviter_name} te invita a colaborar con "
        f"{business_name} en Guaulendar.\n\n"
        "Para aceptar la invitación, abre este enlace y sigue las instrucciones:\n"
        f"{invitation_url}\n\n"
        f"El enlace caduca el {expires_at}. "
        "Si ya tienes una cuenta de Guaulendar, inicia sesión con ella para aceptar. "
        "Si no tienes cuenta, podrás crear tu contraseña desde el enlace.\n\n"
        "El equipo de Guaulendar"
    )
    sent_count = send_mail(
        subject=f"Invitación de {business_name} a Guaulendar",
        message=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[invitation.email],
    )
    if sent_count != 1:
        raise InvitationEmailDeliveryError(
            "El servicio de correo no confirmó el envío."
        )
    return sent_count
