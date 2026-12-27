import json
import re
from datetime import date, datetime, time as dt_time, timedelta
from datetime import timezone as dt_timezone

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .dashboard import format_rupiah
from .models import Rental, Vehicle, VehicleMaintenance


def _parse_date(value, default):
    if not value:
        return default
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return default


def _local_date(value):
    if timezone.is_aware(value):
        return timezone.localtime(value).date()
    return value.date()


def _aware_midnight(day):
    """Awal hari (00:00) di timezone aktif, untuk filter rentang datetime.

    Lookup `__date` membuat Postgres menghitung konversi tanggal per baris
    sehingga index pada kolom datetime tidak terpakai.
    """
    return timezone.make_aware(
        datetime.combine(day, dt_time.min),
        timezone.get_current_timezone(),
    )


def _exclusive_end_date(value):
    return _local_date(value) + timedelta(days=1)


def _date_range(start_date, end_date):
    current = start_date
    while current < end_date:
        yield current
        current += timedelta(days=1)


def _free_date_ranges(start_date, end_date, busy_dates):
    """Gabungkan hari kosong berurutan menjadi satu rentang [awal, akhir).

    Satu event per rentang membuat payload kalender jauh lebih kecil
    dibanding satu event per kendaraan per hari.
    """
    range_start = None
    current = start_date
    while current < end_date:
        if current in busy_dates:
            if range_start is not None:
                yield range_start, current
                range_start = None
        elif range_start is None:
            range_start = current
        current += timedelta(days=1)

    if range_start is not None:
        yield range_start, end_date


def _localize_wall_time(naive_value, tz):
    candidate = naive_value.replace(tzinfo=tz)
    if candidate.astimezone(dt_timezone.utc).astimezone(tz).replace(tzinfo=None) == naive_value:
        return candidate

    for minutes in range(1, 181):
        shifted = naive_value + timedelta(minutes=minutes)
        candidate = shifted.replace(tzinfo=tz)
        if candidate.astimezone(dt_timezone.utc).astimezone(tz).replace(tzinfo=None) == shifted:
            return candidate

    return naive_value.replace(tzinfo=tz)


def _require_view_rental(request):
    if not admin.site.get_model_admin(Rental).has_view_permission(request):
        raise PermissionDenied


def booking_calendar(request):
    _require_view_rental(request)
    context = admin.site.each_context(request)
    context.update({
        'title': 'Kalender Booking',
        'vehicles': Vehicle.objects.order_by('plate_number'),
        'status_options': (
            ('', 'Semua'),
            ('available', 'Tersedia'),
            ('rented', 'Disewa'),
            ('draft', 'Draf'),
            ('maintenance', 'Maintenance'),
        ),
        'events_url': reverse('admin:rental_booking_calendar_events'),
        'reschedule_url': reverse('admin:rental_booking_calendar_reschedule'),
        'rental_add_url': reverse('admin:rentals_rental_add'),
    })
    return TemplateResponse(request, 'admin/kalender_booking.html', context)


def booking_calendar_events(request):
    _require_view_rental(request)
    start_date = _parse_date(request.GET.get('start'), timezone.localdate().replace(day=1))
    end_date = _parse_date(request.GET.get('end'), start_date + timedelta(days=42))
    vehicle_id = request.GET.get('vehicle') or ''
    status = request.GET.get('status') or ''

    vehicle_qs = Vehicle.objects.order_by('plate_number').only(
        'pk', 'plate_number', 'status',
    )
    if vehicle_id:
        vehicle_qs = vehicle_qs.filter(pk=vehicle_id)
    vehicle_ids = list(vehicle_qs.values_list('pk', flat=True))

    range_start = _aware_midnight(start_date)
    range_end = _aware_midnight(end_date)

    events = []
    busy_dates_by_vehicle = {pk: set() for pk in vehicle_ids}

    rentals = list(
        Rental.objects.select_related('vehicle', 'customer').prefetch_related('payments').filter(
            vehicle_id__in=vehicle_ids,
            start_at__lt=range_end,
            expected_return_at__gte=range_start,
        ).exclude(status=Rental.Status.CANCELLED)
    )
    confirmed_rentals = [
        rental for rental in rentals if rental.status != Rental.Status.DRAFT
    ]

    for rental in confirmed_rentals:
        rental_start = max(_local_date(rental.start_at), start_date)
        rental_end = min(_exclusive_end_date(rental.occupied_until), end_date)
        busy_dates_by_vehicle.setdefault(rental.vehicle_id, set()).update(_date_range(rental_start, rental_end))

    if status in ('', 'rented', 'draft'):
        if status == 'rented':
            display_rentals = confirmed_rentals
        elif status == 'draft':
            display_rentals = [
                rental for rental in rentals if rental.status == Rental.Status.DRAFT
            ]
        else:
            display_rentals = rentals

        for rental in display_rentals:
            is_draft = rental.status == Rental.Status.DRAFT
            if is_draft:
                kind = 'draft'
            elif rental.status == Rental.Status.COMPLETED:
                kind = 'completed'
            else:
                kind = 'active'
            rental_start = max(_local_date(rental.start_at), start_date)
            rental_end = min(_exclusive_end_date(rental.occupied_until), end_date)
            change_url = reverse('admin:rentals_rental_change', args=[rental.pk])
            payment_url = f"{reverse('admin:rentals_payment_add')}?rental={rental.pk}"
            period = (
                f'{_local_date(rental.start_at):%d %b %Y} - '
                f'{_local_date(rental.expected_return_at):%d %b %Y} ({rental.rental_days} hari)'
            )
            actions = [{'label': 'Buka order', 'url': change_url, 'primary': True}]
            if not is_draft:
                actions.append({'label': 'Tambah pembayaran', 'url': payment_url, 'primary': False})
            events.append({
                'id': f'rental-{rental.pk}',
                'title': f'{rental.vehicle.plate_number}\n{rental.customer.full_name}',
                'start': rental_start.isoformat(),
                'end': rental_end.isoformat(),
                'allDay': True,
                'editable': kind != 'completed',
                'classNames': ['bk-event', f'bk-event--{kind}'],
                'extendedProps': {
                    'type': 'rental',
                    'kind': kind,
                    'plate_number': rental.vehicle.plate_number,
                    'customer_name': rental.customer.full_name,
                    'status_label': rental.get_status_display(),
                    'detail': {
                        'title': rental.invoice_number,
                        'badge': {'label': rental.get_status_display(), 'status': rental.status},
                        'rows': [
                            ['Pelanggan', rental.customer.full_name],
                            ['Kendaraan', f'{rental.vehicle.plate_number} - {rental.vehicle.brand} {rental.vehicle.model}'],
                            ['Periode', period],
                            ['Total', format_rupiah(rental.total_amount)],
                            ['Sisa pembayaran', format_rupiah(rental.remaining_amount)],
                        ],
                        'actions': actions,
                    },
                },
            })

    maintenances = list(
        VehicleMaintenance.objects.select_related('vehicle').filter(
            vehicle_id__in=vehicle_ids,
            maintenance_date__gte=range_start,
            maintenance_date__lt=range_end,
        ).exclude(status=VehicleMaintenance.Status.CANCELLED)
    )

    for maintenance in maintenances:
        busy_dates_by_vehicle.setdefault(maintenance.vehicle_id, set()).add(
            _local_date(maintenance.maintenance_date)
        )

    if status in ('', 'maintenance'):
        for maintenance in maintenances:
            maintenance_start = _local_date(maintenance.maintenance_date)
            maintenance_end = maintenance_start + timedelta(days=1)
            events.append({
                'id': f'maintenance-{maintenance.pk}',
                'title': f'{maintenance.vehicle.plate_number}\nMaintenance',
                'start': maintenance_start.isoformat(),
                'end': maintenance_end.isoformat(),
                'allDay': True,
                'editable': False,
                'classNames': ['bk-event', 'bk-event--maintenance'],
                'extendedProps': {
                    'type': 'maintenance',
                    'kind': 'maintenance',
                    'plate_number': maintenance.vehicle.plate_number,
                    'customer_name': 'Maintenance',
                    'status_label': maintenance.get_status_display(),
                    'detail': {
                        'title': f'Maintenance {maintenance.vehicle.plate_number}',
                        'badge': {'label': maintenance.get_status_display(), 'status': 'maintenance'},
                        'rows': [
                            ['Kendaraan', f'{maintenance.vehicle.plate_number}'],
                            ['Tanggal', f'{maintenance_start:%d %b %Y}'],
                        ],
                        'actions': [{
                            'label': 'Buka maintenance',
                            'url': reverse('admin:rentals_vehiclemaintenance_change', args=[maintenance.pk]),
                            'primary': True,
                        }],
                    },
                },
            })

    if status in ('', 'available'):
        # Unit yang sedang disewa tetap bisa dibooking untuk tanggal lain.
        available_vehicles = vehicle_qs.exclude(
            status__in=[Vehicle.Status.MAINTENANCE, Vehicle.Status.INACTIVE],
        )
        # Order aktif yang telat kembali: unit belum ada sampai hari ini.
        overdue = Rental.objects.filter(
            vehicle_id__in=vehicle_ids,
            status=Rental.Status.ACTIVE,
            expected_return_at__lt=timezone.now(),
        ).values_list('vehicle_id', 'start_at')
        tomorrow = timezone.localdate() + timedelta(days=1)
        for overdue_vehicle_id, overdue_start in overdue:
            busy_dates_by_vehicle.setdefault(overdue_vehicle_id, set()).update(_date_range(
                max(_local_date(overdue_start), start_date), min(tomorrow, end_date),
            ))
        for vehicle in available_vehicles:
            busy_dates = busy_dates_by_vehicle.get(vehicle.pk, set())
            for free_start, free_end in _free_date_ranges(start_date, end_date, busy_dates):
                add_url = (
                    f"{reverse('admin:rentals_rental_add')}"
                    f"?vehicle={vehicle.pk}&start_at={free_start.isoformat()}+09:00:00"
                )
                events.append({
                    'id': f'available-{vehicle.pk}-{free_start.isoformat()}',
                    'title': f'{vehicle.plate_number}\nTersedia',
                    'start': free_start.isoformat(),
                    'end': free_end.isoformat(),
                    'allDay': True,
                    'editable': False,
                    'classNames': ['bk-event', 'bk-event--available'],
                    'extendedProps': {
                        'type': 'available',
                        'kind': 'available',
                        'vehicle_id': vehicle.pk,
                        'plate_number': vehicle.plate_number,
                        'customer_name': 'Tersedia',
                        'status_label': vehicle.get_status_display(),
                        'detail': {
                            'title': vehicle.plate_number,
                            'badge': {'label': 'Tersedia', 'status': 'available'},
                            'rows': [
                                ['Kendaraan', vehicle.plate_number],
                                ['Kosong', f'{free_start:%d %b} - {free_end - timedelta(days=1):%d %b %Y}'],
                            ],
                            'actions': [{'label': 'Buat booking', 'url': add_url, 'primary': True}],
                        },
                    },
                })

    return JsonResponse(events, safe=False)


@require_POST
def booking_calendar_reschedule(request):
    if not request.user.has_perm('rentals.change_rental'):
        return JsonResponse({'ok': False, 'error': 'Anda tidak diizinkan mengubah jadwal.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Payload tidak valid.'}, status=400)

    event_id = str(payload.get('event_id', ''))
    match = re.fullmatch(r'rental-(\d+)', event_id)
    if not match:
        return JsonResponse({'ok': False, 'error': 'ID booking tidak valid.'}, status=400)

    rental = get_object_or_404(Rental, pk=int(match.group(1)))
    if rental.status == Rental.Status.CANCELLED:
        return JsonResponse({'ok': False, 'error': 'Booking yang dibatalkan tidak dapat di-reschedule.'}, status=400)
    if rental.status == Rental.Status.COMPLETED:
        return JsonResponse({'ok': False, 'error': 'Order yang sudah selesai tidak dapat digeser.'}, status=400)
    new_start_date = _parse_date(payload.get('start'), None)
    if new_start_date is None:
        return JsonResponse({'ok': False, 'error': 'Tanggal mulai tidak valid.'}, status=400)

    current_tz = timezone.get_current_timezone()
    original_start = rental.start_at
    original_end = rental.expected_return_at
    if timezone.is_naive(original_start):
        original_start = timezone.make_aware(original_start, current_tz)
    if timezone.is_naive(original_end):
        original_end = timezone.make_aware(original_end, current_tz)

    duration = (
        original_end.astimezone(dt_timezone.utc)
        - original_start.astimezone(dt_timezone.utc)
    )
    time_of_day = original_start.astimezone(current_tz).timetz().replace(tzinfo=None)
    new_start = _localize_wall_time(
        datetime.combine(new_start_date, time_of_day),
        current_tz,
    )
    new_end = (
        new_start.astimezone(dt_timezone.utc) + duration
    ).astimezone(current_tz)

    changed_fields = ['start_at', 'expected_return_at', 'updated_at']
    if rental.returned_at:
        # Durasi tagihan memakai waktu kembali, jadi harus ikut bergeser.
        rental.returned_at += new_start - original_start
        changed_fields.append('returned_at')
    rental.start_at = new_start
    rental.expected_return_at = new_end

    try:
        rental.save(update_fields=changed_fields)
    except ValidationError as exc:
        message = '; '.join(
            item
            for messages in exc.message_dict.values()
            for item in messages
        ) if hasattr(exc, 'message_dict') else '; '.join(exc.messages)
        return JsonResponse({'ok': False, 'error': message}, status=400)

    return JsonResponse({
        'ok': True,
        'start': _local_date(rental.start_at).isoformat(),
        'end': _exclusive_end_date(rental.expected_return_at).isoformat(),
    })
