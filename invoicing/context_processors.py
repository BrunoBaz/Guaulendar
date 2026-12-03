from .models import EmisorMember


def employee_navigation(request):
    if not request.user.is_authenticated:
        return {"can_manage_employees": False}

    role = (
        EmisorMember.objects.filter(
            user=request.user,
            emisor__is_active=True,
        )
        .order_by("emisor_id")
        .values_list("role", flat=True)
        .first()
    )
    return {"can_manage_employees": role == "OWNER"}
