# Operación y recuperación

## Copias SQLite

La copia contiene la base de datos completa, incluidos datos personales. Guarda el
resultado en una ubicación protegida y separada del equipo que ejecuta la
aplicación. El comando usa la API de respaldo de SQLite y valida la integridad del
archivo antes de finalizar; no sobrescribe archivos existentes.

Desde PowerShell, en la carpeta del proyecto:

```powershell
.\.venv\Scripts\python.exe .\manage.py backup_database --output "E:\Copias\guaulendar-2026-11-10.sqlite3"
```

Programa la ejecución periódica con el Programador de tareas de Windows y rota
copias antiguas según la política de retención que se establezca. Mantén al menos
una copia en otro dispositivo o ubicación protegida.

## Restauración

Detén primero el servidor y cualquier proceso conectado a la base de datos. La
restauración exige confirmación explícita, valida el archivo de entrada y crea
automáticamente una copia de la base activa junto a ella antes de reemplazarla:

```powershell
.\.venv\Scripts\python.exe .\manage.py restore_database --input "E:\Copias\guaulendar-2026-11-10.sqlite3" --confirm
```

Comprueba después el acceso a la aplicación y las migraciones. Conserva tanto la
copia restaurada como la copia `*.pre-restore-*.sqlite3` hasta verificar el
resultado. Los comandos respaldan únicamente la base de datos; si en el futuro se
añaden archivos cargados por usuarios, también habrá que respaldar `MEDIA_ROOT`.

## Auditoría de citas

Los cambios, altas y cierres de citas se registran en el historial de auditoría
del administrador de Django. Los eventos guardan el estado anterior y posterior
de los campos relevantes; los eventos no se pueden crear o eliminar desde el
administrador. Las modificaciones masivas que evitan `Appointment.save()` no
generan eventos.

## Recordatorios push de citas

Las notificaciones usan Web Push estándar y VAPID; no requieren una cuenta con un
proveedor de notificaciones. Cada usuario activa los avisos por dispositivo desde
**Configuración → Notificaciones**. Puede elegir avisos 24 horas y/o 30 minutos
antes. Se notifican el propietario y la persona asignada a la cita. Además, se
envía un recordatorio por correo a los responsables activos del perro que tengan email,
24 horas antes de la cita. Si esta todavía está pendiente, el correo permite abrir
una página segura y confirmar la cita; el estado pasa a **Confirmada** tras pulsar
el botón de aceptación en esa página.

### Claves de Web Push

Genera un par de claves VAPID una sola vez, en un equipo de confianza:

```powershell
vapid --gen --applicationServerKey
```

El comando imprime la clave pública para `WEB_PUSH_VAPID_PUBLIC_KEY` y crea
`private_key.pem`. Convierte la clave privada a DER codificado en base64url para
guardarla como secreto `WEB_PUSH_VAPID_PRIVATE_KEY` en Vercel:

```powershell
python -c "import base64; from cryptography.hazmat.primitives import serialization; key=serialization.load_pem_private_key(open('private_key.pem','rb').read(), password=None); print(base64.urlsafe_b64encode(key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode().rstrip('='))"
```

Configura también `WEB_PUSH_VAPID_SUBJECT` con una dirección `mailto:` de contacto
y `APPOINTMENT_REMINDER_CRON_SECRET` con un valor aleatorio largo. El secreto del
cron también es necesario para los recordatorios por correo aunque no se habilite
Web Push. Si solo se quieren enviar correos, no hacen falta las claves VAPID, pero
sí Brevo o un servidor SMTP y el secreto del cron. No guardes las claves privadas
ni el secreto del cron en el repositorio. Después de configurar las variables,
ejecuta las migraciones.

Puedes generar el secreto del cron localmente con:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Conserva el mismo par VAPID al renovar despliegues; cambiarlo invalida las
suscripciones existentes.

### Cron externo en Vercel Hobby

Vercel Hobby no admite ejecución de cron por minuto. Configura un proveedor de
cron HTTP externo para hacer una petición **GET cada minuto** a:

```text
https://<dominio-de-produccion>/api/cron/appointment-reminders/
```

Incluye esta cabecera, sustituyendo el marcador por el valor configurado en
`APPOINTMENT_REMINDER_CRON_SECRET`:

```text
Authorization: Bearer <secreto>
```

La ruta devuelve un resumen JSON de los avisos enviados y rechaza peticiones sin
el secreto. El cron procesa tanto push como correos y debe ejecutarse aunque no se
usen avisos push, siempre que haya un servicio de correo configurado. Solo las citas
pendientes o confirmadas pueden generar avisos. En
iPhone, Guaulendar debe estar añadida a la pantalla de inicio y abierta como app
web; en todos los dispositivos se requiere permiso para mostrar notificaciones.

### Facturas simplificadas y envío al cliente

Al pulsar **Completar y cobrar** en la agenda, elige si el ticket será físico o
digital. En ese momento se crea la factura simplificada F2 y se intenta registrar
automáticamente en VeriFactu. La opción física abre e imprime el ticket de 80 mm;
la digital envía el PDF al correo del contacto responsable seleccionado.

Si VeriFactu está pendiente o falla, la factura se conserva y el ticket todavía
se puede imprimir o enviar; el documento muestra el estado y el QR cuando
VeriFactu los haya devuelto. Desde el detalle del histórico también se puede
volver a imprimir el ticket o enviarlo manualmente.

Guarda el correo del cliente en **Contactos** y selecciona el destinatario desde
la factura. Para enviar correo en producción, configura `BREVO_API_KEY` y un
`DEFAULT_FROM_EMAIL` verificado en Brevo. Después de desplegar cambios de
esquema, ejecuta las migraciones.
