import base64
import binascii
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from ..models import VerifactuRecord


PAGE_WIDTH = 80 * mm
MARGIN = 5 * mm
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN


class InvoiceDocumentError(RuntimeError):
    """No se pudo preparar el documento de la factura."""


def build_ticket_pdf(invoice):
    service = invoice.service_history
    elements = []

    def add_text(value, font="Helvetica", size=8, align="left", gap=2 * mm):
        lines = simpleSplit(str(value), font, size, CONTENT_WIDTH) or [""]
        elements.append(("text", lines, font, size, align, gap))

    def add_rule(gap=3 * mm):
        elements.append(("rule", gap))

    emisor = invoice.emisor
    add_text(emisor.trade_name or emisor.name, "Helvetica-Bold", 12, "center", 1 * mm)
    if emisor.trade_name and emisor.trade_name != emisor.name:
        add_text(emisor.name, "Helvetica", 8, "center", 1 * mm)
    add_text(f"NIF: {emisor.nif}", align="center", gap=1 * mm)
    if emisor.fiscal_address:
        for address_line in emisor.fiscal_address.splitlines():
            if address_line.strip():
                add_text(address_line.strip(), align="center", gap=1 * mm)

    add_rule()
    add_text("FACTURA SIMPLIFICADA", "Helvetica-Bold", 10, "center", 1 * mm)
    add_text(f"Número: {invoice.number}", align="center", gap=1 * mm)
    add_text(f"Fecha de expedición: {invoice.issue_date:%d/%m/%Y}", align="center")
    add_rule()
    add_text("Concepto", "Helvetica-Bold", 8, gap=1 * mm)
    add_text(invoice.description, gap=2 * mm)

    if service.discount_amount:
        add_text(f"Precio del servicio: {_format_amount(service.price)} €")
        add_text(f"Descuento: -{_format_amount(service.discount_amount)} €")
    for line in invoice.lines.all():
        add_text(
            f"Base imponible (IVA {line.tax_rate:.2f}%): "
            f"{_format_amount(line.base)} €"
        )
        add_text(f"Cuota de IVA: {_format_amount(line.tax_amount)} €")
    add_rule()
    add_text(
        f"TOTAL: {_format_amount(invoice.total)} €",
        "Helvetica-Bold",
        11,
        "right",
        2 * mm,
    )
    payment_method = (
        service.get_payment_method_display()
        if service.payment_method
        else "No indicado"
    )
    add_text(f"Método de pago: {payment_method}", gap=2 * mm)

    record = _get_verifactu_record(invoice)
    if record:
        add_rule()
        add_text(f"Estado VeriFactu: {record.get_estado_display()}", gap=1 * mm)
        if record.registro_id:
            add_text(f"Registro: {record.registro_id}", gap=1 * mm)

    qr_image = _get_qr_image(record)
    if qr_image:
        elements.append(("image", qr_image, 28 * mm))
    elif record and record.url_qr:
        add_text(f"Consulta VeriFactu: {record.url_qr}", size=6, gap=1 * mm)

    total_height = 10 * mm
    for element in elements:
        if element[0] == "text":
            _, lines, _, size, _, gap = element
            total_height += len(lines) * (size + 2) + gap
        elif element[0] == "rule":
            total_height += element[1] + 1 * mm
        else:
            total_height += element[2] + 2 * mm

    buffer = BytesIO()
    document = canvas.Canvas(
        buffer,
        pagesize=(PAGE_WIDTH, total_height),
        pageCompression=1,
    )
    document.setTitle(f"Factura simplificada {invoice.number}")
    document.setAuthor(emisor.name)
    y = total_height - 5 * mm

    for element in elements:
        if element[0] == "text":
            _, lines, font, size, align, gap = element
            document.setFont(font, size)
            for line in lines:
                y -= size + 2
                width = stringWidth(line, font, size)
                if align == "center":
                    x = (PAGE_WIDTH - width) / 2
                elif align == "right":
                    x = PAGE_WIDTH - MARGIN - width
                else:
                    x = MARGIN
                document.drawString(x, y, line)
            y -= gap
        elif element[0] == "rule":
            y -= 1 * mm
            document.setStrokeColor(colors.lightgrey)
            document.line(MARGIN, y, PAGE_WIDTH - MARGIN, y)
            y -= element[1]
        else:
            image_height = element[2]
            y -= image_height
            document.drawImage(
                ImageReader(BytesIO(element[1])),
                (PAGE_WIDTH - image_height) / 2,
                y,
                width=image_height,
                height=image_height,
                preserveAspectRatio=True,
                anchor="c",
                mask="auto",
            )
            y -= 2 * mm

    document.save()
    return buffer.getvalue()


def _format_amount(value):
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _get_verifactu_record(invoice):
    return VerifactuRecord.objects.filter(invoice=invoice).first()


def _get_qr_image(record):
    if not record or not record.qr_image:
        return None
    value = record.qr_image
    if value.startswith(("http://", "https://")):
        return None
    if value.startswith("data:"):
        try:
            value = value.split(",", 1)[1]
        except IndexError as error:
            raise InvoiceDocumentError(
                "El QR de VeriFactu no tiene un formato válido."
            ) from error
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as error:
        raise InvoiceDocumentError("No se pudo decodificar el QR de VeriFactu.") from error
