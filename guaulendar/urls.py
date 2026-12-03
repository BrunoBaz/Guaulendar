"""
URL configuration for guaulendar project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.templatetags.static import static
from django.urls import include, path
from django.views.generic import RedirectView

from appointments.views import (
    appointment_email_confirmation,
    appointments,
    dispatch_appointment_reminders,
    notification_settings,
    push_subscription_api,
)
from clients.views import contact_detail, contacts
from dogs.views import dog_detail, dogs_list
from historial.views import service_history, service_history_detail

from .views import service_worker

urlpatterns = [
    path('admin/', admin.site.urls),
    # Se sirve desde la raíz para que su alcance cubra toda la aplicación.
    path('sw.js', service_worker, name='service_worker'),
    path(
        'favicon.ico',
        RedirectView.as_view(
            url=static('images/guaulendar-favicon.ico'),
            permanent=True,
        ),
    ),
    path(
        'favicon.png',
        RedirectView.as_view(
            url=static('images/guaulendar-favicon-48.png'),
            permanent=True,
        ),
    ),
    path('contacts/', contacts, name='contacts'),
    path('contacts/<uuid:public_id>/', contact_detail, name='contact_detail'),
    path('dogs/', dogs_list, name='dogs_list'),
    path('dogs/<uuid:public_id>/', dog_detail, name='dog_detail'),
    path('service_history/', service_history, name='service_history'),
    path('service_history/<uuid:public_id>/', service_history_detail, name='service_history_detail'),
    path('notifications/', notification_settings, name='notification_settings'),
    path(
        'notifications/api/subscription/',
        push_subscription_api,
        name='push_subscription_api',
    ),
    path(
        'api/cron/appointment-reminders/',
        dispatch_appointment_reminders,
        name='dispatch_appointment_reminders',
    ),
    path(
        'appointments/confirm/<str:token>/',
        appointment_email_confirmation,
        name='appointment_email_confirmation',
    ),
    path('', include('accounts.urls')),
    path('', include('invoicing.urls')),
    path('', appointments, name='appointments'),

    path('__reload__/', include('django_browser_reload.urls')),
]

# Una dirección que no existe lleva al usuario a una pantalla válida con un aviso.
handler404 = "accounts.views.page_not_found"
