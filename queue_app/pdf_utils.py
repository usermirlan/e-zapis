import io
import os
import reportlab
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.barcode import qr, code128
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF


def _register_fonts():
    """Кириллицаны колдогон шрифттерди каттоо (Render / Docker / Windows)."""
    if 'DejaVu' in pdfmetrics.getRegisteredFontNames() and 'DejaVu-Bold' in pdfmetrics.getRegisteredFontNames():
        return 'DejaVu', 'DejaVu-Bold'

    # 1. Долбоордун ичинен же системадан издөө
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates_reg = [
        os.path.join(base_dir, 'static', 'fonts', 'DejaVuSans.ttf'),
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
        'C:/Windows/Fonts/arial.ttf',
        '/tmp/DejaVuSans.ttf',
    ]
    candidates_bold = [
        os.path.join(base_dir, 'static', 'fonts', 'DejaVuSans-Bold.ttf'),
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
        'C:/Windows/Fonts/arialbd.ttf',
        '/tmp/DejaVuSans-Bold.ttf',
    ]

    reg_path = next((p for p in candidates_reg if os.path.exists(p)), None)
    bold_path = next((p for p in candidates_bold if os.path.exists(p)), None)

    # 2. Эгер бири же экөө тең жок болсо, /tmp папкасына жүктөп алабыз
    if not reg_path or not bold_path:
        try:
            import urllib.request
            urls = {
                '/tmp/DejaVuSans.ttf': 'https://github.com/dejavu-fonts/dejavu-fonts/raw/master/ttf/DejaVuSans.ttf',
                '/tmp/DejaVuSans-Bold.ttf': 'https://github.com/dejavu-fonts/dejavu-fonts/raw/master/ttf/DejaVuSans-Bold.ttf',
            }
            for dst, url in urls.items():
                if not os.path.exists(dst) or os.path.getsize(dst) < 50000:
                    urllib.request.urlretrieve(url, dst)
            if os.path.exists('/tmp/DejaVuSans.ttf'):
                reg_path = '/tmp/DejaVuSans.ttf'
            if os.path.exists('/tmp/DejaVuSans-Bold.ttf'):
                bold_path = '/tmp/DejaVuSans-Bold.ttf'
        except Exception:
            pass

    # 3. Каттоо (bold жок болсо да, кулабай reg шрифтин колдонобуз)
    if reg_path:
        try:
            pdfmetrics.registerFont(TTFont('DejaVu', reg_path))
            if bold_path:
                pdfmetrics.registerFont(TTFont('DejaVu-Bold', bold_path))
                return 'DejaVu', 'DejaVu-Bold'
            return 'DejaVu', 'DejaVu'
        except Exception:
            pass

    vera = os.path.join(os.path.dirname(reportlab.__file__), 'fonts', 'Vera.ttf')
    if os.path.exists(vera):
        pdfmetrics.registerFont(TTFont('VeraFont', vera))
        return 'VeraFont', 'VeraFont'

    return 'Helvetica', 'Helvetica-Bold'

def _draw_qr_code(c, data_str, x, y, size_mm=28):
    """Вектордук QR-код тартуу."""
    qr_widget = qr.QrCodeWidget(data_str)
    bounds = qr_widget.getBounds()
    w = bounds[2] - bounds[0]
    h = bounds[3] - bounds[1]
    size = size_mm * mm
    d = Drawing(size, size, transform=[size / w, 0, 0, size / h, 0, 0])
    d.add(qr_widget)
    renderPDF.draw(d, c, x, y)


def _draw_clinic_stamp(c, center_x, center_y, doctor_name, font_reg, font_bold):
    """Клиниканын расмий көк тегерек мөөрүн чийүү."""
    c.saveState()
    stamp_blue = colors.HexColor('#1d4ed8')
    c.setStrokeColor(stamp_blue)
    c.setFillColor(stamp_blue)

    # Сырткы жана ички тегеректер
    c.setLineWidth(1.8)
    c.circle(center_x, center_y, 17 * mm, stroke=1, fill=0)
    c.setLineWidth(0.7)
    c.circle(center_x, center_y, 15.2 * mm, stroke=1, fill=0)
    c.circle(center_x, center_y, 10.5 * mm, stroke=1, fill=0)

    # Мөөрдүн ичиндеги тексттер
    c.setFont(font_bold, 6.2)
    c.drawCentredString(center_x, center_y + 12.2 * mm, 'КЫРГЫЗСКАЯ РЕСПУБЛИКА')
    c.drawCentredString(center_x, center_y - 13.8 * mm, '• МЕДЗАПИСЬ • E-ZAPIS •')

    c.setFont(font_bold, 7.2)
    c.drawCentredString(center_x, center_y + 2.2 * mm, 'ДЛЯ СПРАВОК')
    c.drawCentredString(center_x, center_y - 1.5 * mm, 'И ТАЛОНОВ')

    c.setFont(font_reg, 5.5)
    short_doc = (doctor_name or 'Врач-специалист')[:22]
    c.drawCentredString(center_x, center_y - 5.5 * mm, short_doc)
    c.restoreState()


def generate_ticket_pdf(appointment, verify_url):
    """Бейтаптын электрондук талонун расмий PDF түрүндө түзүү."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    font_reg, font_bold = _register_fonts()

    # Негизги рамка
    card_x = 25 * mm
    card_w = width - 50 * mm
    card_top = height - 25 * mm
    card_h = 155 * mm
    card_bottom = card_top - card_h

    c.setStrokeColor(colors.HexColor('#0d9488'))
    c.setLineWidth(1.5)
    c.roundRect(card_x, card_bottom, card_w, card_h, 6 * mm, stroke=1, fill=0)

    # Жогорку жашыл тилке
    header_h = 24 * mm
    c.setFillColor(colors.HexColor('#0f766e'))
    c.roundRect(card_x, card_top - header_h, card_w, header_h, 6 * mm, stroke=0, fill=1)
    c.rect(card_x, card_top - header_h, card_w, 6 * mm, stroke=0, fill=1)

    c.setFillColor(colors.white)
    c.setFont(font_bold, 15)
    c.drawString(card_x + 8 * mm, card_top - 10 * mm, 'МЕДЗАПИСЬ · ЭЛЕКТРОННЫЙ ТАЛОН')
    c.setFont(font_reg, 9.5)
    c.drawString(card_x + 8 * mm, card_top - 17 * mm, 'Система предварительной записи и электронной очереди')

    # Талон номери блогу
    y = card_top - 34 * mm
    c.setFillColor(colors.HexColor('#f0fdfa'))
    c.setStrokeColor(colors.HexColor('#99f6e4'))
    c.setLineWidth(1)
    c.roundRect(card_x + 8 * mm, y - 16 * mm, card_w - 16 * mm, 20 * mm, 4 * mm, stroke=1, fill=1)

    c.setFillColor(colors.HexColor('#0f766e'))
    c.setFont(font_bold, 10)
    c.drawString(card_x + 13 * mm, y - 4 * mm, 'НОМЕР ВАШЕЙ ОЧЕРЕДИ:')
    c.setFont(font_bold, 22)
    c.drawString(card_x + 13 * mm, y - 13 * mm, f'ТАЛОН № {appointment.queue_number}')

    c.setFont(font_bold, 10)
    c.drawRightString(card_x + card_w - 13 * mm, y - 6 * mm, f'Дата: {appointment.time_slot.date.strftime("%d.%m.%Y")}')
    c.drawRightString(card_x + card_w - 13 * mm, y - 13 * mm, f'Время: {appointment.time_slot.time.strftime("%H:%M")}')

    # Деталдар
    y -= 28 * mm
    patient_name = appointment.patient.get_full_name() or appointment.patient.username
    cabinet = appointment.specialist.cabinet or 'уточняйте в регистратуре'
    rows = [
        ('Пациент:', patient_name),
        ('Врач-специалист:', appointment.specialist.get_full_name()),
        ('Направление:', appointment.service.name),
        ('Кабинет приёма:', f'Кабинет № {cabinet}'),
        ('Статус записи:', appointment.get_status_display()),
    ]
    for lbl, val in rows:
        c.setFillColor(colors.HexColor('#64748b'))
        c.setFont(font_reg, 10)
        c.drawString(card_x + 10 * mm, y, lbl)
        c.setFillColor(colors.HexColor('#0f172a'))
        c.setFont(font_bold, 10.5)
        c.drawString(card_x + 52 * mm, y, str(val))
        y -= 8 * mm

    # Бөлүүчү үзүк сызык
    y -= 3 * mm
    c.setStrokeColor(colors.HexColor('#cbd5e1'))
    c.setDash(3, 3)
    c.line(card_x + 8 * mm, y, card_x + card_w - 8 * mm, y)
    c.setDash()

    # QR-код, Штрих-код жана Мөөр
    _draw_qr_code(c, verify_url, card_x + 10 * mm, card_bottom + 12 * mm, size_mm=27)

    barcode_val = f'EZAPIS-{appointment.id:05d}-Q{appointment.queue_number}'
    barcode = code128.Code128(barcode_val, barHeight=11 * mm, barWidth=0.33 * mm)
    barcode.drawOn(c, card_x + 44 * mm, card_bottom + 22 * mm)

    c.setFillColor(colors.HexColor('#475569'))
    c.setFont(font_reg, 8)
    c.drawString(card_x + 45 * mm, card_bottom + 17 * mm, f'Код проверки: {barcode_val}')
    c.drawString(card_x + 45 * mm, card_bottom + 12 * mm, 'Подойдите к кабинету за 10 минут до приёма.')

    _draw_clinic_stamp(
        c, card_x + card_w - 26 * mm, card_bottom + 25 * mm,
        appointment.specialist.get_full_name(), font_reg, font_bold
    )

    c.showPage()
    c.save()
    buf.seek(0)
    return buf.getvalue()


def generate_certificate_pdf(appointment, record, verify_url):
    """Врачтын медициналык справкасын (протоколун) расмий PDF түрүндө түзүү."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    font_reg, font_bold = _register_fonts()

    margin = 20 * mm
    content_w = width - 2 * margin
    y = height - 22 * mm

    # Шапка клиники
    c.setFillColor(colors.HexColor('#0f766e'))
    c.rect(margin, y - 18 * mm, content_w, 20 * mm, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont(font_bold, 14)
    c.drawString(margin + 6 * mm, y - 7 * mm, 'МЕДИЦИНСКИЙ ЦЕНТР «МЕДЗАПИСЬ» (E-ZAPIS)')
    c.setFont(font_reg, 9)
    c.drawString(margin + 6 * mm, y - 14 * mm, 'Официальный протокол амбулаторного осмотра и медицинская справка')

    y -= 28 * mm
    c.setFillColor(colors.HexColor('#0f172a'))
    c.setFont(font_bold, 13)
    c.drawCentredString(width / 2, y, f'МЕДИЦИНСКАЯ СПРАВКА № {record.id:04d}-{appointment.queue_number}')

    y -= 6 * mm
    c.setFont(font_reg, 9.5)
    c.setFillColor(colors.HexColor('#475569'))
    c.drawCentredString(width / 2, y, f'Дата выдачи: {appointment.time_slot.date.strftime("%d.%m.%Y")} г.')

    # Бейтап жана врач тууралуу таблица
    y -= 12 * mm
    c.setStrokeColor(colors.HexColor('#cbd5e1'))
    c.setFillColor(colors.HexColor('#f8fafc'))
    c.roundRect(margin, y - 42 * mm, content_w, 45 * mm, 3 * mm, stroke=1, fill=1)

    patient = appointment.patient
    dob = patient.date_of_birth.strftime('%d.%m.%Y') if getattr(patient, 'date_of_birth', None) else 'не указана'
    info_rows = [
        ('Пациент (ФИО):', patient.get_full_name() or patient.username),
        ('Дата рождения:', dob),
        ('Телефон / Email:', patient.phone or patient.email or '—'),
        ('Лечащий врач:', f'{appointment.specialist.get_full_name()} ({appointment.service.name})'),
        ('Дата и время приёма:', f'{appointment.time_slot.date.strftime("%d.%m.%Y")} в {appointment.time_slot.time.strftime("%H:%M")}'),
    ]
    row_y = y - 6 * mm
    for lbl, val in info_rows:
        c.setFillColor(colors.HexColor('#64748b'))
        c.setFont(font_reg, 9.5)
        c.drawString(margin + 5 * mm, row_y, lbl)
        c.setFillColor(colors.HexColor('#0f172a'))
        c.setFont(font_bold, 9.5)
        c.drawString(margin + 52 * mm, row_y, str(val))
        row_y -= 7.5 * mm

    # Бөлүмдөр: Даттануу, Диагноз, Сунуштар
    y -= 52 * mm

    def draw_text_block(title, body_text, curr_y):
        c.setFillColor(colors.HexColor('#0f766e'))
        c.setFont(font_bold, 11)
        c.drawString(margin, curr_y, title)
        curr_y -= 5.5 * mm

        lines = simpleSplit(body_text or 'Не указано', font_reg, 10, content_w - 8 * mm)
        box_h = max(14 * mm, len(lines) * 5.2 * mm + 6 * mm)

        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor('#cbd5e1'))
        c.roundRect(margin, curr_y - box_h + 3 * mm, content_w, box_h, 2.5 * mm, stroke=1, fill=1)

        c.setFillColor(colors.HexColor('#0f172a'))
        c.setFont(font_reg, 10)
        text_y = curr_y - 3 * mm
        for line in lines:
            c.drawString(margin + 4 * mm, text_y, line)
            text_y -= 5.2 * mm

        return curr_y - box_h - 5 * mm

    if appointment.complaint:
        y = draw_text_block('1. Жалобы при обращении:', appointment.complaint, y)
    y = draw_text_block('2. Клинический диагноз:', record.diagnosis, y)
    y = draw_text_block('3. Назначения и рекомендации врача:', record.recommendations, y)

    # Төмөнкү бөлүк: Врачтын колу, Мөөр, QR жана Штрих-код
    footer_y = 48 * mm
    c.setStrokeColor(colors.HexColor('#94a3b8'))
    c.line(margin, footer_y + 18 * mm, margin + 85 * mm, footer_y + 18 * mm)
    c.setFillColor(colors.HexColor('#334155'))
    c.setFont(font_reg, 8.5)
    c.drawString(margin, footer_y + 13 * mm, f'Подпись врача: _________________ / {appointment.specialist.get_full_name()}')

    # Штрих-код
    barcode_val = f'MEDCERT-{record.id:05d}-A{appointment.id}'
    barcode = code128.Code128(barcode_val, barHeight=10 * mm, barWidth=0.32 * mm)
    barcode.drawOn(c, margin, footer_y - 6 * mm)
    c.setFont(font_reg, 7.5)
    c.drawString(margin, footer_y - 10 * mm, f'Регистрационный штрих-код: {barcode_val}')

    # Мөөр жана QR-код
    _draw_clinic_stamp(
        c, width - margin - 52 * mm, footer_y + 6 * mm,
        appointment.specialist.get_full_name(), font_reg, font_bold
    )
    _draw_qr_code(c, verify_url, width - margin - 28 * mm, footer_y - 8 * mm, size_mm=27)

    c.showPage()
    c.save()
    buf.seek(0)
    return buf.getvalue()