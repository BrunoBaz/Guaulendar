from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth import get_user_model, login, views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import Resolver404, reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.defaults import page_not_found as default_page_not_found

from invoicing.models import EmployeeInvitation, EmisorMember
from invoicing.services.employee_invitations import hash_invitation_token

from .forms import RegisterForm

HOME_URL_NAME = "appointments"


def register(request):
    """Registro público: la cuenta y su negocio emisor se crean en un solo paso."""
    if request.user.is_authenticated:
        return redirect(HOME_URL_NAME)

    form = RegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(
            request,
            "Cuenta creada. Tu negocio ya está configurado para emitir facturas.",
        )
        return redirect(HOME_URL_NAME)

    return render(request, "accounts/register.html", {"form": form})


def accept_employee_invitation(request, token):
    token_hash = hash_invitation_token(token)
    invitation = (
        EmployeeInvitation.objects.select_related("emisor")
        .filter(token_hash=token_hash)
        .first()
    )
    if not _invitation_is_valid(invitation, token_hash):
        return render(
            request,
            "accounts/accept_employee_invitation.html",
            {"invitation_invalid": True},
            status=410,
        )

    User = get_user_model()
    invited_user = _find_user_for_invitation(invitation.email)
    if invited_user:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), reverse("login"))
        if not _user_matches_invitation(request.user, invitation.email):
            return render(
                request,
                "accounts/accept_employee_invitation.html",
                {
                    "invitation": invitation,
                    "account_mismatch": True,
                    "account_email": request.user.email or request.user.get_username(),
                },
                status=403,
            )
        if request.method == "POST":
            with transaction.atomic():
                locked_invitation = EmployeeInvitation.objects.select_for_update().select_related(
                    "emisor"
                ).get(pk=invitation.pk)
                if not _invitation_is_valid(locked_invitation, token_hash):
                    return render(
                        request,
                        "accounts/accept_employee_invitation.html",
                        {"invitation_invalid": True},
                        status=410,
                    )
                EmisorMember.objects.get_or_create(
                    emisor=locked_invitation.emisor,
                    user=request.user,
                    defaults={"role": "STAFF"},
                )
                locked_invitation.accepted_at = timezone.now()
                locked_invitation.save(update_fields=("accepted_at", "updated_at"))
            messages.success(
                request,
                f"Ya formas parte de {invitation.emisor.trade_name or invitation.emisor.name}.",
            )
            return redirect("appointments")
        return render(
            request,
            "accounts/accept_employee_invitation.html",
            {
                "invitation": invitation,
                "existing_account": True,
                "account_email": request.user.email or request.user.get_username(),
            },
        )

    if request.user.is_authenticated:
        return render(
            request,
            "accounts/accept_employee_invitation.html",
            {
                "invitation": invitation,
                "account_mismatch": True,
                "account_email": request.user.email or request.user.get_username(),
            },
            status=403,
        )

    invited_user = User(username=invitation.email, email=invitation.email)
    form = SetPasswordForm(
        invited_user,
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            locked_invitation = EmployeeInvitation.objects.select_for_update().select_related(
                "emisor"
            ).get(pk=invitation.pk)
            if not _invitation_is_valid(locked_invitation, token_hash):
                return render(
                    request,
                    "accounts/accept_employee_invitation.html",
                    {"invitation_invalid": True},
                    status=410,
                )
            if _find_user_for_invitation(locked_invitation.email):
                return redirect_to_login(request.get_full_path(), reverse("login"))
            invited_user = form.save()
            EmisorMember.objects.create(
                emisor=locked_invitation.emisor,
                user=invited_user,
                role="STAFF",
            )
            locked_invitation.accepted_at = timezone.now()
            locked_invitation.save(update_fields=("accepted_at", "updated_at"))
        login(request, invited_user)
        messages.success(
            request,
            f"Tu cuenta está lista y ya formas parte de "
            f"{invitation.emisor.trade_name or invitation.emisor.name}.",
        )
        return redirect("appointments")

    return render(
        request,
        "accounts/accept_employee_invitation.html",
        {
            "invitation": invitation,
            "form": form,
            "existing_account": False,
        },
    )


def _find_user_for_invitation(email):
    User = get_user_model()
    return (
        User.objects.filter(username__iexact=email).first()
        or User.objects.filter(email__iexact=email).order_by("pk").first()
    )


def _user_matches_invitation(user, email):
    email = email.casefold()
    return any(
        value.casefold() == email
        for value in (user.email, user.get_username())
        if value
    )


def _invitation_is_valid(invitation, token_hash):
    return bool(
        invitation
        and invitation.token_hash == token_hash
        and invitation.accepted_at is None
        and invitation.expires_at > timezone.now()
        and invitation.emisor.is_active
    )


@login_required
def account_settings(request):
    return render(request, "accounts/account_settings.html")


class PasswordChangeView(auth_views.PasswordChangeView):
    """Cambio de contraseña de la cuenta que tiene la sesión abierta."""

    template_name = "accounts/password_change.html"
    success_url = reverse_lazy(HOME_URL_NAME)

    def form_valid(self, form):
        messages.success(self.request, "Contraseña actualizada.")
        return super().form_valid(form)


def offline(request):
    """Aviso que muestra el service worker cuando no hay conexión."""
    return render(request, "accounts/offline.html")


def page_not_found(request, exception):
    """404 de una dirección que no existe: se avisa y se vuelve a una pantalla válida.

    Solo actúa cuando la URL no resuelve (`Resolver404`). Los 404 que lanza una vista
    (un perro de otro negocio, una cuenta sin negocio asignado) siguen siendo un 404.
    """
    if not isinstance(exception, Resolver404):
        return default_page_not_found(request, exception)

    if not request.user.is_authenticated:
        return redirect("login")

    messages.error(request, "No se pudo acceder a esa página: la dirección no existe.")
    return redirect(_return_url(request))


def _return_url(request):
    """Pantalla desde la que se intentó el acceso y, si no se sabe, la pantalla general."""
    referer = request.META.get("HTTP_REFERER", "")
    allowed = {request.get_host()}
    if referer and url_has_allowed_host_and_scheme(
        referer, allowed, require_https=request.is_secure()
    ):
        if urlsplit(referer).path != request.path:
            return referer
    return reverse(HOME_URL_NAME)
