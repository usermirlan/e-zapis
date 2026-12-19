"""
Логика голосового и текстового помощника по подбору врача (RU + KG).

Анализирует жалобу пациента или голосовую команду, определяет подходящую
специальность или конкретного врача и возвращает ближайшие свободные
будущие слоты (с учётом периодов отсутствия SpecialistAbsence).
"""
from datetime import timedelta
import re

from django.urls import reverse
from django.utils import timezone

from .models import Service, Specialist, SpecialistAbsence, TimeSlot, future_slots_q

# Ключевые слова (основы слов) на русском и кыргызском → паттерн названия услуги
SYMPTOM_RULES = [
    {
        'service_patterns': ['стоматолог'],
        'keywords': [
            'зуб', 'десн', 'дёсн', 'кариес', 'пломб', 'стоматолог', 'челюст', 'брекет', 'удалить зуб',
            'тиш', 'бүйлө', 'буйло',
        ],
    },
    {
        'service_patterns': ['офтальмолог', 'окулист'],
        'keywords': [
            'глаз', 'зрен', 'очки', 'очков', 'линз', 'слез', 'слёз', 'офтальмолог', 'окулист', 'век',
            'көз', 'коз', 'көрүү', 'коруу', 'көз айнек', 'коз айнек', 'көзүм', 'козум',
        ],
    },
    {
        'service_patterns': ['кардиолог'],
        'keywords': [
            'сердц', 'давлен', 'пульс', 'экг', 'аритм', 'гипертон', 'кардиолог', 'тахикард',
            'жүрөк', 'журок', 'жүрөг', 'журог', 'кан басым', 'көкүрөк', 'кокурок',
        ],
    },
    {
        'service_patterns': ['педиатр'],
        'keywords': [
            'ребен', 'ребён', 'детск', 'малыш', 'педиатр', 'прививк', 'сын', 'дочк',
            'бала', 'балам', 'наристе', 'кызым', 'уулум', 'бөбөк', 'бобок',
        ],
    },
    {
        'service_patterns': ['узи', 'диагностик'],
        'keywords': [
            'узи', 'живот', 'печен', 'почк', 'желуд', 'беремен', 'желчн', 'щитовид',
            'бөйрөк', 'бойрок', 'боор', 'ичим', 'ич оору', 'ашказан', 'кош бойлуу',
        ],
    },
    {
        'service_patterns': ['лаборатор', 'анализ'],
        'keywords': [
            'анализ', 'кров', 'моч', 'лаборатор', 'гормон', 'биохим', 'сдать',
            'кан тапшыр', 'заара', 'лаборатория',
        ],
    },
    {
        'service_patterns': ['травматолог', 'хирург', 'ортопед'],
        'keywords': [
            'травм', 'перелом', 'вывих', 'сустав', 'колен', 'ушиб', 'растяжен', 'хирург', 'ортопед',
            'сынды', 'сынык', 'муун', 'тизе', 'бут оору', 'колум', 'белим',
        ],
    },
    {
        'service_patterns': ['невролог', 'невропатолог'],
        'keywords': [
            'невролог', 'мигрен', 'головокруж', 'бессонниц', 'онемен', 'спин', 'поясниц',
            'нерв', 'уйкусуз', 'баш айлан',
        ],
    },
    {
        'service_patterns': ['терап'],
        'keywords': [
            'терапевт', 'температур', 'кашел', 'кашл', 'горл', 'насморк', 'простуд', 'грипп',
            'голов', 'слабост', 'орви', 'жар', 'озноб', 'ангин', 'ухо', 'нос',
            'жөтөл', 'жотол', 'тамак', 'сасык тумоо', 'башым', 'баш оору', 'ысытма', 'алсызд',
            'дене табы', 'кулак', 'мурун', 'ооруп жата',
        ],
    },
]

NAV_RULES = [
    {
        'url_name': 'my_appointments',
        'label_ru': 'Открыть «Мои записи»',
        'label_ky': '«Менин жазылууларымды» ачуу',
        'reply_ru': 'Открываю раздел «Мои записи», где вы можете посмотреть талоны, перенести или отменить приём.',
        'reply_ky': '«Менин жазылууларым» бөлүмүн ачам — талондоруңузду көрүп, которуп же жокко чыгара аласыз.',
        'keywords': ['мои запис', 'мой талон', 'мои талон', 'кабинет', 'отменить запис', 'перенести запис',
                     'менин жазылу', 'талонум', 'жазууларым', 'жеке кабинет'],
    },
    {
        'url_name': 'services',
        'label_ru': 'Открыть каталог услуг',
        'label_ky': 'Кызматтар каталогун ачуу',
        'reply_ru': 'Вот раздел со всеми медицинскими направлениями и услугами клиники.',
        'reply_ky': 'Клиниканын бардык медициналык кызматтары жана багыттары ушул бөлүмдө.',
        'keywords': ['все услуг', 'список услуг', 'какие услуг', 'направлен', 'кызматтар', 'багыттар'],
    },
    {
        'url_name': 'specialists',
        'label_ru': 'Открыть всех врачей',
        'label_ky': 'Бардык дарыгерлерди ачуу',
        'reply_ru': 'Показываю полный каталог всех доступных врачей клиники.',
        'reply_ky': 'Клиниканын бардык дарыгерлеринин тизмесин көрсөтөм.',
        'keywords': ['все врач', 'список врач', 'все специалист', 'бардык дарыгер', 'врачтар тизме'],
    },
]

KYRGYZ_MARKERS = re.compile(r'[өүңӨҮҢ]|(?:ооруп|тишим|көзүм|козум|башым|жүрөг|журог|ичим|балам|жазыл|дарыгер|кызмат)')


def _detect_lang(text, default_lang='ru'):
    if KYRGYZ_MARKERS.search(text):
        return 'ky'
    return 'ky' if default_lang == 'ky' else 'ru'


def _get_absent_dates(specialist, today):
    absences = SpecialistAbsence.objects.filter(specialist=specialist, end_date__gte=today)
    absent = set()
    for ab in absences:
        cur = max(ab.start_date, today)
        while cur <= ab.end_date:
            absent.add(cur)
            cur += timedelta(days=1)
    return absent


def _serialize_specialist(specialist, today, max_slots=5):
    absent = _get_absent_dates(specialist, today)
    slots_qs = (
        TimeSlot.objects.filter(future_slots_q(), specialist=specialist, is_available=True)
        .exclude(date__in=absent)
        .order_by('date', 'time')[:max_slots]
    )
    tomorrow = today + timedelta(days=1)
    slots_out = []
    for sl in slots_qs:
        if sl.date == today:
            d_lbl = 'Сегодня'
        elif sl.date == tomorrow:
            d_lbl = 'Завтра'
        else:
            d_lbl = sl.date.strftime('%d.%m')
        slots_out.append({
            'id': sl.pk,
            'date': sl.date.isoformat(),
            'date_label': d_lbl,
            'time': sl.time.strftime('%H:%M'),
            'booking_url': reverse('booking', args=[sl.pk]),
        })

    return {
        'id': specialist.pk,
        'full_name': specialist.get_full_name(),
        'service_name': specialist.service.name,
        'cabinet': specialist.cabinet,
        'experience_years': specialist.experience_years,
        'photo_url': specialist.photo.url if specialist.photo else None,
        'detail_url': reverse('specialist_detail', args=[specialist.pk]),
        'slots': slots_out,
    }


def analyze_voice_query(raw_query, lang_code='ru'):
    """Анализирует голосовой/текстовый запрос пациента и подбирает врачей со слотами."""
    query = (raw_query or '').strip()
    lang = _detect_lang(query, default_lang=lang_code)
    q_low = query.lower()

    if not q_low:
        return {
            'status': 'empty',
            'lang': lang,
            'reply': (
                'Эмне тынчсыздандырып жатканын айтыңыз же жазыңыз — мисалы: «Тишим ооруп жатат» же «Көзүм ооруйт».'
                if lang == 'ky' else
                'Опишите жалобу или назовите врача — например: «Болит зуб», «Проверить зрение» или «Записаться на УЗИ».'
            ),
            'speech_text': '',
            'specialists': [],
        }

    # 1) Навигационные команды
    for nav in NAV_RULES:
        if any(kw in q_low for kw in nav['keywords']):
            reply = nav['reply_ky'] if lang == 'ky' else nav['reply_ru']
            return {
                'status': 'navigate',
                'lang': lang,
                'reply': reply,
                'speech_text': reply,
                'navigate_url': reverse(nav['url_name']),
                'navigate_label': nav['label_ky'] if lang == 'ky' else nav['label_ru'],
                'specialists': [],
            }

    today = timezone.localdate()
    active_specs = list(
        Specialist.objects.filter(is_active=True).select_related('service').order_by('last_name', 'first_name')
    )

    # 2) Прямой поиск по имени/фамилии врача (с учётом падежей RU/KG: Батырову, Мирланга и т.д.)
    tokens = [t for t in re.findall(r'[а-яёөүңa-z]+', q_low) if len(t) >= 4]
    name_matches = []
    for sp in active_specs:
        name_parts = [p for p in re.findall(r'[а-яёөүңa-z]+', sp.get_full_name().lower()) if len(p) >= 4]
        matched = False
        for part in name_parts:
            stem = part[:-1] if len(part) >= 6 else part
            if any(part in tok or tok in part or (len(stem) >= 4 and tok.startswith(stem)) for tok in tokens):
                matched = True
                break
        if matched:
            name_matches.append(sp)

    if name_matches:
        serialized = [_serialize_specialist(sp, today) for sp in name_matches[:3]]
        first = serialized[0]
        if lang == 'ky':
            reply = f'Дарыгер табылды: {first["full_name"]} ({first["service_name"]}). Жакынкы бош убакытты тандап жазыла аласыз.'
        else:
            reply = f'Нашёл врача: {first["full_name"]} ({first["service_name"]}). Выберите удобный слот ниже для записи.'
        return {
            'status': 'matched',
            'lang': lang,
            'matched_service': first['service_name'],
            'reply': reply,
            'speech_text': reply,
            'specialists': serialized,
        }

    # 3) Сопоставление симптомов со специальностью
    matched_service = None
    best_score = 0
    active_services = list(Service.objects.filter(is_active=True))

    # 3a) Сначала прямое упоминание названия услуги из БД
    for svc in active_services:
        svc_low = svc.name.lower()
        svc_stem = svc_low[:5] if len(svc_low) >= 5 else svc_low
        if svc_low in q_low or svc_stem in q_low:
            matched_service = svc
            best_score = 10
            break

    # 3b) Если не назвали напрямую — ищем по словарю симптомов
    if matched_service is None:
        best_rule = None
        for rule in SYMPTOM_RULES:
            score = sum(1 for kw in rule['keywords'] if kw in q_low)
            if score > best_score:
                best_score = score
                best_rule = rule

        if best_rule is not None:
            for svc in active_services:
                svc_low = svc.name.lower()
                if any(pat in svc_low for pat in best_rule['service_patterns']):
                    matched_service = svc
                    break

    if matched_service is not None:
        specs_in_svc = [sp for sp in active_specs if sp.service_id == matched_service.pk]
        if specs_in_svc:
            serialized = [_serialize_specialist(sp, today) for sp in specs_in_svc[:3]]
            first = serialized[0]
            slot_hint = ''
            if first['slots']:
                s0 = first['slots'][0]
                slot_hint = (
                    f' Жакынкы бош убакыт: {s0["date_label"]} саат {s0["time"]}.'
                    if lang == 'ky' else
                    f' Ближайшее свободное время: {s0["date_label"]} в {s0["time"]}.'
                )
            if lang == 'ky':
                reply = f'Сизге «{matched_service.name}» багыты ылайыктуу. Сунушталган дарыгер: {first["full_name"]}.{slot_hint}'
            else:
                reply = f'По вашей жалобе подходит направление «{matched_service.name}». Рекомендуемый врач: {first["full_name"]}.{slot_hint}'
            return {
                'status': 'matched',
                'lang': lang,
                'matched_service': matched_service.name,
                'reply': reply,
                'speech_text': reply,
                'specialists': serialized,
            }

        # Направление определили, но в нём сейчас 0 врачей — честно сообщаем и показываем доступных
        fallback_specs = [_serialize_specialist(sp, today, max_slots=3) for sp in active_specs[:3]]
        if lang == 'ky':
            reply = (
                f'Сизге «{matched_service.name}» бөлүмү ылайыктуу, бирок азыр бул багытта бош дарыгер жок. '
                f'Кааласаңыз, төмөндөгү жеткиликтүү дарыгерлерди карап көрүңүз.'
            )
        else:
            reply = (
                f'По вашей жалобе подходит «{matched_service.name}», но сейчас по этому направлению '
                f'нет свободных специалистов. Посмотрите доступных врачей клиники ниже.'
            )
        return {
            'status': 'no_doctors_in_specialty',
            'lang': lang,
            'matched_service': matched_service.name,
            'reply': reply,
            'speech_text': reply,
            'navigate_url': reverse('specialists'),
            'navigate_label': 'Все врачи клиники' if lang == 'ru' else 'Бардык дарыгерлер',
            'specialists': fallback_specs,
        }

    # 4) Fallback: ничего не совпало — предлагаем доступных врачей
    fallback_specs = [_serialize_specialist(sp, today, max_slots=3) for sp in active_specs[:3]]
    if lang == 'ky':
        reply = (
            'Кечиресиз, так адистикти аныктай албадым. Кайсы жериңиз ооруп жатканын тактап айтыңыз '
            '(мисалы: «тишим», «көзүм», «УЗИ») же төмөндөгү дарыгерди тандаңыз.'
        )
    else:
        reply = (
            'Не удалось точно определить специальность. Уточните симптом '
            '(например: «болит зуб», «проверить зрение», «УЗИ») или выберите доступного врача ниже.'
        )
    return {
        'status': 'fallback',
        'lang': lang,
        'reply': reply,
        'speech_text': reply,
        'navigate_url': reverse('specialists'),
        'navigate_label': 'Перейти к списку врачей' if lang == 'ru' else 'Дарыгерлер тизмесине өтүү',
        'specialists': fallback_specs,
    }
