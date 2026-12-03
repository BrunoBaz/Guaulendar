from django.urls import path

from . import views

urlpatterns = [
    path(
        "employees/",
        views.employees,
        name="employees",
    ),
    path(
        "invoicing/services/<uuid:public_id>/",
        views.invoice_service,
        name="invoice_service",
    ),
    path(
        "invoicing/services/<uuid:public_id>/ticket/",
        views.invoice_ticket,
        name="invoice_ticket",
    ),
]
