import csv
import json

from django.contrib import admin
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, get_object_or_404
from django.template.response import TemplateResponse
from django.views.decorators.http import require_POST
from decimal import Decimal
from django.db.models import Sum, Q
from datetime import datetime, timedelta, date, time
from django.urls import reverse
from django.utils.html import format_html
from django.utils import timezone
from django.utils.encoding import smart_str

from .dashboard import apply_rental_menu_groups, get_dashboard_context
from .context_processors import THEME_SESSION_KEY
from .models import (
    Customer,
    ExpenseType,
    MaintenanceCategory,
    MaintenanceVendor,
    OtherExpense,
    Payment,
    Rental,
    Vehicle,
    VehicleCategory,
    VehicleMaintenance,
    VehiclePhoto,
    UserThemePreference,
)
from .forms import (
    RentalAdminLoginForm,
    MAX_FILE_SIZE,
    MONEY_FIELD_NAMES,
    RentalForm,
    RupiahField,
    VehiclePhotoForm,
    upload_to_supabase,
)
from .views import booking_calendar, booking_calendar_events, booking_calendar_reschedule


admin.site.site_header = 'Zandev POS'
admin.site.site_title = 'Zandev POS'
admin.site.index_title = 'Zandev POS Admin'
admin.site.login_form = RentalAdminLoginForm


def format_rupiah(value):
    if value is None:
        return '-'

    amount = f'{value:,.2f}'.replace(',', '_').replace('.', ',').replace('_', '.')
    # Tanpa ",00" bila bilangan bulat, sama dengan format input Rupiah.
    if amount.endswith(',00'):
        amount = amount[:-3]
    return f'Rp{amount}'


def export_selected_to_csv(modeladmin, request, queryset):
    """Admin action: export selected objects to CSV and return as download."""
    opts = modeladmin.model._meta
    now = timezone.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{opts.app_label}_{opts.model_name}_{now}.csv"

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)

    # Use model fields for CSV columns
    fields = [f for f in modeladmin.model._meta.fields]
    header = [smart_str(f.verbose_name) for f in fields]
    writer.writerow(header)

    for obj in queryset:
        row = []
        for f in fields:
            try:
                val = getattr(obj, f.name)
            except Exception:
                val = ''
            if isinstance(val, datetime) and timezone.is_aware(val):
                val = timezone.localtime(val)
            # callables
            if callable(val):
                try:
                    val = val()
                except Exception:
                    val = str(val)
            row.append(smart_str(val))
        writer.writerow(row)

    return response


class BaseModelAdmin(admin.ModelAdmin):
    """
    Base ModelAdmin that replaces the default empty choice label ("---------")
    with a localized label ('pilih..') and ensures choice fields include that
    label when blank. This applies across the admin when other ModelAdmin
    classes inherit from this base.
    """
    # Teks halaman form: nama singkat objek, subjudul, kartu bantuan, contoh isian.
    page_noun = ''
    page_intro = ''
    side_tip = ''
    placeholders = {}

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in MONEY_FIELD_NAMES:
            kwargs['form_class'] = RupiahField
        form_field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if form_field is not None and db_field.name in self.placeholders:
            form_field.widget.attrs['placeholder'] = self.placeholders[db_field.name]
        return form_field

    def render_change_form(self, request, context, add=False, change=False, form_url='', obj=None):
        if self.page_noun:
            context.update(photo_first=add and self.model is Vehicle and '_popup' not in request.GET,
                           page_noun=self.page_noun, page_intro=self.page_intro if add else '',
                           side_tip=self.side_tip if add else '')
            if add:
                context['title'] = f'Tambah {self.page_noun}'
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if 'empty_label' not in kwargs:
            kwargs['empty_label'] = 'pilih..'
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        form_field = super().formfield_for_choice_field(db_field, request, **kwargs)
        if form_field is None:
            return form_field

        # Ensure choices is a mutable list so we can modify the empty label.
        choices = list(form_field.choices)
        if choices:
            # If the first choice is the empty value, replace its label.
            if choices[0][0] == '':
                choices[0] = ('', 'pilih..')
            else:
                # If no empty choice exists but the model field allows blank,
                # insert an empty choice at the front.
                if getattr(db_field, 'blank', False):
                    choices.insert(0, ('', 'pilih..'))

        form_field.choices = choices
        return form_field


@admin.register(Customer)
class CustomerAdmin(BaseModelAdmin):
    page_noun = 'pelanggan'
    page_intro = 'Data penyewa untuk dipakai di order rental'
    placeholders = {
        'full_name': 'Sesuai KTP/SIM',
        'identity_number': 'Nomor KTP atau SIM',
        'phone_number': '0812 3456 7890',
        'email': 'nama@contoh.com (opsional)',
        'address': 'Jalan, RT/RW, kota',
    }
    change_form_template = 'admin/rentals/rental/change_form.html'
    fieldsets = (
        ('Identitas', {'fields': ('full_name', 'identity_number')}),
        ('Kontak & alamat', {'fields': (('phone_number', 'email'), 'address')}),
    )
    list_display = ['full_name', 'identity_number', 'phone_number', 'email']
    search_fields = ['full_name', 'identity_number', 'phone_number', 'email']
    list_per_page = 25


@admin.register(VehicleCategory)
class VehicleCategoryAdmin(BaseModelAdmin):
    page_noun = 'kategori kendaraan'
    page_intro = 'Pengelompokan unit, misalnya MPV atau city car'
    side_tip = 'Hanya nama kategori. Deskripsi bisa dilengkapi belakangan.'
    placeholders = {
        'name': 'Contoh: MPV',
        'description': 'Keterangan singkat (opsional)',
    }
    change_form_template = 'admin/rentals/rental/change_form.html'
    fieldsets = (
        ('Kategori', {'fields': ('name', 'description')}),
    )
    list_display = ['name', 'description']
    search_fields = ['name']


class VehiclePhotoInline(admin.TabularInline):
    model = VehiclePhoto
    template = "admin/edit_inline/tabular_vehicle_photos.html"
    extra = 0
    max_num = 5
    can_delete = False
    fields = ('url', 'order')
    readonly_fields = ('url', 'order')
    verbose_name = 'Foto kendaraan'
    verbose_name_plural = 'Foto kendaraan (maks. 5, @max 1MB)'

    class Media:
        css = {"all": ("admin/css/vehicle_photos_inline.css",)}
        js = ("admin/js/vehicle_photos_inline.js",)

    def get_queryset(self, request):
        return super().get_queryset(request).order_by('order')

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return True


@admin.register(Vehicle)
class VehicleAdmin(BaseModelAdmin):
    page_noun = 'kendaraan'
    page_intro = 'Unit baru yang siap disewakan'
    placeholders = {
        'plate_number': 'B 1234 ABC',
        'brand': 'Toyota',
        'model': 'Avanza',
        'year': '2024',
        'color': 'Hitam',
        'odometer': '45200',
        'daily_rate': '0',
        'deposit_amount': '0',
        'notes': 'Kelengkapan, kondisi bodi, dll.',
    }
    fieldsets = (
        ('Identitas unit', {'fields': (('plate_number', 'category'), ('brand', 'model', 'year', 'color'))}),
        ('Spesifikasi & kondisi', {'fields': (('transmission', 'fuel_type'), ('seat_count', 'odometer', 'status'))}),
        ('Catatan', {'fields': ('notes',)}),
        ('Harga sewa', {'classes': ('rental-side',), 'fields': ('daily_rate', 'deposit_amount')}),
    )
    list_display = [
        'plate_number',
        'brand',
        'model',
        'category',
        'year',
        'status',
        'daily_rate_rupiah',
    ]
    list_filter = ['status', 'category', 'transmission', 'fuel_type']
    search_fields = ['plate_number', 'brand', 'model']
    list_per_page = 25
    inlines = [VehiclePhotoInline]

    @admin.display(description='Tarif harian')
    def daily_rate_rupiah(self, obj):
        return format_rupiah(obj.daily_rate)


@admin.register(MaintenanceCategory)
class MaintenanceCategoryAdmin(BaseModelAdmin):
    page_noun = 'kategori maintenance'
    page_intro = 'Jenis pekerjaan yang dicatat saat maintenance'
    side_tip = 'Nama dan jenis maintenance. Deskripsi opsional.'
    placeholders = {
        'name': 'Contoh: Ganti oli mesin',
        'description': 'Keterangan singkat (opsional)',
    }
    change_form_template = 'admin/rentals/rental/change_form.html'
    fieldsets = (
        ('Kategori maintenance', {'fields': (('name', 'category_type'), 'description')}),
    )
    list_display = ['name', 'category_type', 'description']
    list_filter = ['category_type']
    search_fields = ['name', 'description']
    list_per_page = 25


@admin.register(MaintenanceVendor)
class MaintenanceVendorAdmin(BaseModelAdmin):
    page_noun = 'bengkel'
    page_intro = 'Data bengkel dipakai saat mencatat maintenance kendaraan'
    side_tip = 'Hanya nama bengkel. Data lain bisa dilengkapi belakangan.'
    placeholders = {
        'name': 'Contoh: Bengkel Maju Jaya',
        'contact_person': 'Nama yang bisa dihubungi',
        'phone_number': '0812 3456 7890',
        'address': 'Jalan, kota',
        'notes': 'Jam buka, spesialisasi, dll.',
    }
    change_form_template = 'admin/rentals/rental/change_form.html'
    fieldsets = (
        ('Identitas bengkel', {'fields': ('name', ('contact_person', 'phone_number'))}),
        ('Alamat & catatan', {'fields': (('address', 'notes'),)}),
    )
    list_display = ['name', 'contact_person', 'phone_number']
    search_fields = ['name', 'contact_person', 'phone_number', 'address']
    list_per_page = 25


@admin.register(VehicleMaintenance)
class VehicleMaintenanceAdmin(BaseModelAdmin):
    page_noun = 'maintenance kendaraan'
    page_intro = 'Catat perawatan dan biaya bengkel untuk satu kendaraan'
    list_display = [
        'maintenance_date',
        'vehicle',
        'category',
        'vendor',
        'status_badge',
        'total_cost_rupiah',
    ]
    list_filter = ['status', 'category', 'vendor', 'maintenance_date']
    autocomplete_fields = ['vehicle', 'category', 'vendor']
    search_fields = [
        'vehicle__plate_number',
        'vehicle__brand',
        'vehicle__model',
        'category__name',
        'vendor__name',
        'issue_description',
        'parts_replaced',
    ]
    readonly_fields = ['total_cost_rupiah']
    date_hierarchy = 'maintenance_date'
    list_per_page = 25

    fieldsets = (
        ('Kendaraan & jenis', {
            'fields': (('vehicle', 'category'), 'vendor'),
        }),
        ('Jadwal & status', {
            'fields': (('maintenance_date', 'odometer'), 'status'),
        }),
        ('Detail pekerjaan', {
            'fields': ('issue_description', ('parts_replaced', 'notes')),
        }),
        ('Biaya', {
            'classes': ('rental-side',),
            'fields': ('total_cost',),
        }),
    )

    @admin.display(description='Status')
    def status_badge(self, obj):
        classes = {
            VehicleMaintenance.Status.PLANNED: 'rental-status-badge--planned',
            VehicleMaintenance.Status.IN_PROGRESS: 'rental-status-badge--in-progress',
            VehicleMaintenance.Status.COMPLETED: 'rental-status-badge--completed',
            VehicleMaintenance.Status.CANCELLED: 'rental-status-badge--cancelled',
        }
        return format_html(
            '<span class="rental-status-badge {}">{}</span>',
            classes.get(obj.status, ''),
            obj.get_status_display(),
        )

    @admin.display(description='Biaya')
    def total_cost_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.total_cost)


@admin.register(ExpenseType)
class ExpenseTypeAdmin(BaseModelAdmin):
    page_noun = 'jenis biaya'
    page_intro = 'Pengelompokan biaya operasional lain'
    side_tip = 'Hanya nama jenis biaya. Deskripsi opsional.'
    placeholders = {
        'name': 'Contoh: Pajak kendaraan',
        'description': 'Keterangan singkat (opsional)',
    }
    change_form_template = 'admin/rentals/rental/change_form.html'
    fieldsets = (
        ('Jenis biaya', {'fields': ('name', 'description')}),
    )
    list_display = ['name', 'description']
    search_fields = ['name', 'description']
    list_per_page = 25


@admin.register(OtherExpense)
class OtherExpenseAdmin(BaseModelAdmin):
    page_noun = 'biaya lain'
    page_intro = 'Catat pengeluaran operasional di luar maintenance'
    list_display = [
        'invoice_number',
        'expense_date',
        'expense_type',
        'payee',
        'status_badge',
        'total_cost_rupiah',
    ]
    list_filter = ['status', 'expense_type', 'expense_date']
    autocomplete_fields = ['expense_type']
    search_fields = [
        'invoice_number',
        'expense_type__name',
        'payee',
        'description',
        'reference_number',
        'notes',
    ]
    readonly_fields = ['invoice_number', 'total_cost_rupiah']
    date_hierarchy = 'expense_date'
    list_per_page = 25

    fieldsets = (
        ('Informasi biaya', {
            'fields': (
                ('invoice_number', 'expense_type'),
                ('expense_date', 'payee'),
                'status',
            ),
        }),
        ('Detail', {
            'fields': ('description', ('reference_number', 'notes')),
        }),
        ('Nominal', {
            'classes': ('rental-side',),
            'fields': ('total_cost',),
        }),
    )

    @admin.display(description='Status')
    def status_badge(self, obj):
        classes = {
            OtherExpense.Status.PLANNED: 'rental-status-badge--planned',
            OtherExpense.Status.IN_PROGRESS: 'rental-status-badge--in-progress',
            OtherExpense.Status.COMPLETED: 'rental-status-badge--completed',
            OtherExpense.Status.CANCELLED: 'rental-status-badge--cancelled',
        }
        return format_html(
            '<span class="rental-status-badge {}">{}</span>',
            classes.get(obj.status, ''),
            obj.get_status_display(),
        )

    @admin.display(description='Biaya')
    def total_cost_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.total_cost)


class PaymentInline(admin.TabularInline):
    model = Payment
    template = 'admin/rentals/edit_inline/payments.html'
    extra = 0
    fields = ['payment_date', 'method', 'amount', 'invoice_number', 'reference_number', 'notes']
    readonly_fields = ['invoice_number']
    verbose_name = 'Pembayaran'
    verbose_name_plural = 'Pembayaran'

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in MONEY_FIELD_NAMES:
            kwargs['form_class'] = RupiahField
        return super().formfield_for_dbfield(db_field, request, **kwargs)


class OtherExpenseInline(admin.TabularInline):
    model = OtherExpense
    extra = 0
    can_delete = False
    fields = ['invoice_number', 'expense_type', 'expense_date', 'status', 'total_cost', 'description']
    readonly_fields = ['invoice_number', 'expense_type', 'expense_date', 'status', 'total_cost', 'description']
    verbose_name = 'Biaya tambahan otomatis'
    verbose_name_plural = 'Biaya tambahan otomatis'

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Rental)
class RentalAdmin(BaseModelAdmin):
    page_noun = 'order rental'
    page_intro = 'Order baru disimpan sebagai draf sebelum diaktifkan'
    list_display = [
        'invoice_number',
        'customer',
        'vehicle',
        'start_at',
        'expected_return_at',
        'status_badge',
        'total_amount_rupiah',
        'remaining_amount_rupiah',
    ]
    list_filter = ['status', 'start_at', 'expected_return_at']
    search_fields = ['invoice_number', 'customer__full_name', 'vehicle__plate_number']
    readonly_fields = [
        'invoice_number',
        'status_badge',
        'subtotal_rupiah',
        'total_amount_rupiah',
        'paid_amount_rupiah',
        'remaining_amount_rupiah',
        'overpaid_amount_rupiah',
        'duration_display',
    ]
    form = RentalForm
    inlines = [PaymentInline, OtherExpenseInline]
    date_hierarchy = 'start_at'
    list_per_page = 25
    autocomplete_fields = ['customer', 'vehicle']

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('customer', 'vehicle')
            .prefetch_related('payments')
        )

    fieldsets = (
        ('Pelanggan & kendaraan', {
            'fields': (
                ('invoice_number', 'status_badge'),
                ('customer', 'vehicle'),
                'notes',
            ),
        }),
        ('Jadwal & odometer', {
            'fields': (
                ('start_at', 'expected_return_at'),
                ('returned_at', 'start_odometer'),
                'end_odometer',
            ),
        }),
        ('Tarif & biaya', {
            'fields': (
                ('daily_rate', 'discount_amount'),
                ('additional_fee', 'additional_fee_description'),
                'deposit_amount',
            ),
        }),
        ('Ringkasan', {
            'classes': ('rental-side', 'rental-summary'),
            'fields': (
                'duration_display',
                'subtotal_rupiah',
                'total_amount_rupiah',
                'paid_amount_rupiah',
                'remaining_amount_rupiah',
                'overpaid_amount_rupiah',
            ),
        }),
    )

    class Media:
        js = ('admin/js/rental_calculator.js',)

    @admin.display(description='Status')
    def status_badge(self, obj):
        if obj is None:
            return format_html(
                '<span class="rental-status-badge rental-status-badge--draft">{}</span>',
                Rental.Status.DRAFT.label,
            )

        classes = {
            Rental.Status.DRAFT: 'rental-status-badge--draft',
            Rental.Status.ACTIVE: 'rental-status-badge--active',
            Rental.Status.COMPLETED: 'rental-status-badge--completed',
            Rental.Status.CANCELLED: 'rental-status-badge--cancelled',
        }
        return format_html(
            '<span class="rental-status-badge {}">{}</span>',
            classes.get(obj.status, ''),
            obj.get_status_display(),
        )

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        for field_name in ('start_at', 'expected_return_at'):
            raw_value = request.GET.get(field_name)
            if not raw_value:
                continue

            try:
                parsed_value = datetime.fromisoformat(raw_value)
            except ValueError:
                continue

            if timezone.is_naive(parsed_value):
                parsed_value = timezone.make_aware(parsed_value, timezone.get_current_timezone())
            initial[field_name] = parsed_value

        return initial

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.status != Rental.Status.DRAFT:
            return False
        return super().has_delete_permission(request, obj)

    def _save_status(self, request, obj, new_status, success_message):
        previous_status = obj.status
        obj.status = new_status
        try:
            obj.save(update_fields=['status', 'updated_at'])
        except ValidationError as exc:
            obj.status = previous_status
            self.message_user(request, '; '.join(exc.messages), level='error')
            return

        self.log_change(request, obj, [{"changed": {"fields": ["status"]}}])
        self.message_user(request, success_message)

    def response_change(self, request, obj):
        if '_activate_rental' in request.POST:
            if obj.status == Rental.Status.DRAFT:
                previous_status = obj.status
                obj.status = Rental.Status.ACTIVE
                try:
                    obj.save(update_fields=['status', 'updated_at'])
                except ValidationError as exc:
                    obj.status = previous_status
                    self.message_user(request, '; '.join(exc.messages), level='error')
                else:
                    self.log_change(request, obj, [{"changed": {"fields": ["status"]}}])
                    self.message_user(request, f'Transaksi {obj.invoice_number} berhasil diaktifkan.')
            else:
                self.message_user(request, 'Hanya transaksi berstatus draf yang dapat diaktifkan.', level='warning')
            return HttpResponseRedirect(request.path)

        if '_complete_rental' in request.POST:
            if obj.status == Rental.Status.ACTIVE:
                self._save_status(
                    request,
                    obj,
                    Rental.Status.COMPLETED,
                    f'Transaksi {obj.invoice_number} berhasil diselesaikan.',
                )
            else:
                self.message_user(request, 'Hanya transaksi berstatus aktif yang dapat diselesaikan.', level='warning')
            return HttpResponseRedirect(request.path)

        if '_cancel_rental' in request.POST:
            if obj.status == Rental.Status.ACTIVE:
                self._save_status(
                    request,
                    obj,
                    Rental.Status.CANCELLED,
                    f'Transaksi {obj.invoice_number} berhasil dibatalkan.',
                )
            else:
                self.message_user(request, 'Hanya transaksi berstatus aktif yang dapat dibatalkan.', level='warning')
            return HttpResponseRedirect(request.path)

        return super().response_change(request, obj)

    @admin.display(description='Durasi')
    def duration_display(self, obj):
        if obj is None or not obj.pk:
            return '-'
        return f'{obj.rental_days} hari'

    @admin.display(description='Subtotal')
    def subtotal_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.subtotal)

    @admin.display(description='Total')
    def total_amount_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.total_amount)

    @admin.display(description='Sudah dibayar')
    def paid_amount_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.paid_amount)

    @admin.display(description='Sisa pembayaran')
    def remaining_amount_rupiah(self, obj):
        if obj is None:
            return '-'
        return format_rupiah(obj.remaining_amount)

    @admin.display(description='Kelebihan bayar')
    def overpaid_amount_rupiah(self, obj):
        if obj is None or not obj.overpaid_amount:
            return '-'
        return format_rupiah(obj.overpaid_amount)


@admin.register(Payment)
class PaymentAdmin(BaseModelAdmin):
    page_noun = 'pembayaran'
    page_intro = 'Catat pembayaran untuk satu order rental'
    list_display = ['invoice_number', 'rental', 'payment_date', 'method', 'amount_rupiah', 'reference_number']
    list_filter = ['method', 'payment_date']
    search_fields = ['invoice_number', 'rental__invoice_number', 'reference_number']
    date_hierarchy = 'payment_date'
    autocomplete_fields = ['rental']
    readonly_fields = ['invoice_number']
    # Rental.__str__ menyentuh customer; ikutkan agar tidak 1 query per baris.
    list_select_related = ('rental', 'rental__customer')

    fieldsets = (
        ('Pembayaran', {
            'fields': ('rental', 'payment_date', 'method', 'amount'),
        }),
        ('Referensi & catatan', {
            'fields': (('reference_number', 'invoice_number'), 'notes'),
        }),
    )

    class Media:
        js = ('admin/js/rental_payment_form.js',)

    @admin.display(description='Jumlah pembayaran')
    def amount_rupiah(self, obj):
        return format_rupiah(obj.amount)


_original_admin_index = admin.site.index
_original_admin_app_index = admin.site.app_index
_original_each_context = admin.site.each_context


def rental_each_context(request):
    context = _original_each_context(request)
    if 'available_apps' in context:
        apply_rental_menu_groups(context['available_apps'])
    return context


RECENT_ACTION_LABELS = {
    ADDITION: 'Dibuat',
    CHANGE: 'Diubah',
    DELETION: 'Dihapus',
}


def get_recent_actions(user, limit=8):
    """Tindakan terakhir user; entri beruntun yang sama digabung."""
    entries = (
        LogEntry.objects.filter(user=user)
        .select_related('content_type')
        .order_by('-action_time')[:limit * 4]
    )
    actions = []
    seen = set()
    for entry in entries:
        key = (entry.content_type_id, entry.object_id, entry.action_flag)
        if key in seen:
            continue
        seen.add(key)
        actions.append({
            'title': entry.object_repr,
            'model': entry.content_type.name.capitalize() if entry.content_type else 'Konten tidak diketahui',
            'label': RECENT_ACTION_LABELS.get(entry.action_flag, 'Diubah'),
            'flag': entry.action_flag,
            'url': None if entry.is_deletion() else entry.get_admin_url(),
            'time': entry.action_time,
        })
        if len(actions) >= limit:
            break
    return actions


def rental_admin_index(request, extra_context=None):
    context = dict(extra_context or {})
    context.update(get_dashboard_context(request))
    context['recent_actions'] = get_recent_actions(request.user)
    response = _original_admin_index(request, context)
    if hasattr(response, 'context_data') and response.context_data is not None:
        apply_rental_menu_groups(response.context_data.get('app_list', []))
        apply_rental_menu_groups(response.context_data.get('available_apps', []))
    return response


def rental_admin_app_index(request, app_label, extra_context=None):
    # Redirect certain app index pages back to the admin home
    if app_label in ('rentals', 'auth'):
        url = reverse('admin:index')
        query = request.GET.urlencode()
        if query:
            url = f'{url}?{query}'
        return redirect(url)
    return _original_admin_app_index(request, app_label, extra_context)


admin.site.each_context = rental_each_context
admin.site.index = rental_admin_index
admin.site.app_index = rental_admin_app_index

# Register global admin action for exporting selected items to CSV
try:
    admin.site.add_action(export_selected_to_csv, name='export_selected_to_csv')
except Exception:
    # ignore if already registered or running in environments where add_action isn't available
    pass


# -- Financial report views & urls -------------------------------------------------
def parse_date_range(request):
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()
    today = timezone.localtime().date()
    default_start = today.replace(day=1)
    # calculate last day of month
    next_month = (default_start.replace(day=28) + timedelta(days=4))
    default_end = next_month - timedelta(days=next_month.day)

    try:
        start = date.fromisoformat(start_str) if start_str else default_start
    except Exception:
        start = default_start
    try:
        end = date.fromisoformat(end_str) if end_str else default_end
    except Exception:
        end = default_end
    return start, end


def _date_range_bounds(start_date, end_date):
    """Ubah rentang tanggal menjadi rentang datetime sadar-timezone.

    Lookup `__date` mencegah Postgres memakai index pada kolom datetime.
    """
    current_tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(start_date, time.min), current_tz)
    end = timezone.make_aware(
        datetime.combine(end_date + timedelta(days=1), time.min),
        current_tz,
    )
    return start, end


def _require_report_permission(request):
    for model in (Payment, OtherExpense, VehicleMaintenance):
        if not admin.site.get_model_admin(model).has_view_permission(request):
            raise PermissionDenied


def _photo_permission_error(request):
    if request.user.has_perm('rentals.change_vehicle'):
        return None
    return JsonResponse({'ok': False, 'error': 'Tidak diizinkan.'}, status=403)


def financial_report(request):
    _require_report_permission(request)
    start_date, end_date = parse_date_range(request)
    start_dt, end_dt = _date_range_bounds(start_date, end_date)

    payments_qs = Payment.objects.filter(payment_date__gte=start_dt, payment_date__lt=end_dt)
    payments_total = payments_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0')

    other_qs = OtherExpense.objects.filter(expense_date__gte=start_dt, expense_date__lt=end_dt).exclude(status=OtherExpense.Status.CANCELLED)
    other_total = other_qs.exclude(status=OtherExpense.Status.PLANNED).aggregate(total=Sum('total_cost'))['total'] or Decimal('0')

    maintenance_qs = VehicleMaintenance.objects.filter(maintenance_date__gte=start_dt, maintenance_date__lt=end_dt).exclude(status=VehicleMaintenance.Status.CANCELLED)
    maintenance_total = maintenance_qs.exclude(status=VehicleMaintenance.Status.PLANNED).aggregate(total=Sum('total_cost'))['total'] or Decimal('0')

    income_total = payments_total
    expenses_total = other_total + maintenance_total
    profit = income_total - expenses_total

    payments = list(payments_qs.order_by('payment_date'))
    other_expenses = list(other_qs.order_by('expense_date'))
    maintenances = list(maintenance_qs.order_by('maintenance_date'))

    # Create lightweight display objects with rupiah-formatted fields for template.
    payments_display = [
        {
            **{'obj': p},
            'amount_fmt': format_rupiah(getattr(p, 'amount', None)),
        }
        for p in payments
    ]
    other_expenses_display = [
        {
            **{'obj': o},
            'total_cost_fmt': format_rupiah(o.total_cost) if o.status != OtherExpense.Status.PLANNED else '-',
            'is_excluded': o.status == OtherExpense.Status.PLANNED,
            'status_label': o.get_status_display(),
        }
        for o in other_expenses
    ]
    maintenances_display = [
        {
            **{'obj': m},
            'total_cost_fmt': format_rupiah(m.total_cost) if m.status != VehicleMaintenance.Status.PLANNED else '-',
            'is_excluded': m.status == VehicleMaintenance.Status.PLANNED,
            'status_label': m.get_status_display(),
        }
        for m in maintenances
    ]

    context = admin.site.each_context(request)
    context.update({
        'title': 'Laporan Keuangan',
        'start_date': start_date,
        'end_date': end_date,
        'payments_total': payments_total,
        'other_total': other_total,
        'maintenance_total': maintenance_total,
        'income_total': income_total,
        'expenses_total': expenses_total,
        'profit': profit,
        'payments_total_fmt': format_rupiah(payments_total),
        'other_total_fmt': format_rupiah(other_total),
        'maintenance_total_fmt': format_rupiah(maintenance_total),
        'income_total_fmt': format_rupiah(income_total),
        'expenses_total_fmt': format_rupiah(expenses_total),
        'profit_fmt': format_rupiah(profit),
        'payments_display': payments_display,
        'other_expenses_display': other_expenses_display,
        'maintenances_display': maintenances_display,
        # keep original querysets for potential other uses
        'payments': payments,
        'other_expenses': other_expenses,
        'maintenances': maintenances,
    })
    return TemplateResponse(request, 'admin/financial_report.html', context)


def financial_report_csv(request):
    _require_report_permission(request)
    start_date, end_date = parse_date_range(request)
    start_dt, end_dt = _date_range_bounds(start_date, end_date)

    payments_qs = Payment.objects.filter(payment_date__gte=start_dt, payment_date__lt=end_dt).select_related('rental')
    other_qs = OtherExpense.objects.filter(expense_date__gte=start_dt, expense_date__lt=end_dt).exclude(status=OtherExpense.Status.CANCELLED)
    maintenance_qs = VehicleMaintenance.objects.filter(maintenance_date__gte=start_dt, maintenance_date__lt=end_dt).exclude(status=VehicleMaintenance.Status.CANCELLED).select_related('vendor')
    now = timezone.now().strftime("%Y%m%d_%H%M%S")
    filename = f"financial_report_{start_date}_{end_date}_{now}.csv"

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)

    writer.writerow([
        'Tipe',
        'Tanggal',
        'Referensi',
        'Deskripsi',
        'Kredit',
        'Debit'
    ])

    # Pembayaran (Kredit)
    for p in payments_qs:
        writer.writerow([
            'Pembayaran',
            timezone.localtime(p.payment_date).strftime('%Y-%m-%d'),
            getattr(p, 'invoice_number', getattr(p.rental, 'invoice_number', '')),
            p.notes,
            p.amount,
            '',
        ])

    # Biaya Lain (Debit)
    for o in other_qs:
        is_planned = o.status == OtherExpense.Status.PLANNED
        writer.writerow([
            f'Biaya Lain ({o.get_status_display()})' if is_planned else 'Biaya Lain',
            timezone.localtime(o.expense_date).strftime('%Y-%m-%d'),
            getattr(o, 'invoice_number', getattr(o, 'reference_number', '')),
            o.description,
            '',
            '' if is_planned else o.total_cost,
        ])

    # Maintenance (Debit)
    for m in maintenance_qs:
        is_planned = m.status == VehicleMaintenance.Status.PLANNED
        writer.writerow([
            f'Maintenance ({m.get_status_display()})' if is_planned else 'Maintenance',
            timezone.localtime(m.maintenance_date).strftime('%Y-%m-%d'),
            m.vendor.name if m.vendor else '',
            m.issue_description,
            '',
            '' if is_planned else m.total_cost,
        ])

    total_kredit = payments_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0')
    total_debit = (
        (other_qs.exclude(status=OtherExpense.Status.PLANNED).aggregate(total=Sum('total_cost'))['total'] or Decimal('0'))
        + (maintenance_qs.exclude(status=VehicleMaintenance.Status.PLANNED).aggregate(total=Sum('total_cost'))['total'] or Decimal('0'))
    )
    writer.writerow([])
    writer.writerow(['', '', '', 'TOTAL', total_kredit, total_debit])

    return response


from django.urls import path


@require_POST
def vehicle_photo_upload(request, vehicle_id):
    denied = _photo_permission_error(request)
    if denied:
        return denied
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    count = VehiclePhoto.objects.filter(vehicle=vehicle).count()
    if count >= 5:
        return JsonResponse({"ok": False, "error": "Maksimal 5 foto per kendaraan."}, status=400)

    image = request.FILES.get("image")
    if not image:
        return JsonResponse({"ok": False, "error": "Pilih gambar untuk diupload."}, status=400)

    if image.size > MAX_FILE_SIZE:
        return JsonResponse({"ok": False, "error": "Ukuran gambar maksimal 1 MB."}, status=400)

    try:
        url = upload_to_supabase(image, vehicle.id)
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"Gagal upload: {e}"}, status=500)

    last_order = VehiclePhoto.objects.filter(vehicle=vehicle).count()
    photo = VehiclePhoto(vehicle=vehicle, url=url, order=last_order + 1)
    photo.save()

    return JsonResponse({
        "ok": True,
        "photo": {
            "id": photo.id,
            "url": photo.url,
            "order": photo.order,
        }
    })


@require_POST
def vehicle_photo_delete(request, vehicle_id, photo_id):
    denied = _photo_permission_error(request)
    if denied:
        return denied
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    photo = get_object_or_404(VehiclePhoto, pk=photo_id, vehicle=vehicle)
    photo.delete()
    return JsonResponse({"ok": True})


@require_POST
def vehicle_photo_update_order(request, vehicle_id, photo_id):
    denied = _photo_permission_error(request)
    if denied:
        return denied
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    photo = get_object_or_404(VehiclePhoto, pk=photo_id, vehicle=vehicle)
    new_order = request.POST.get("order")
    if new_order is not None:
        try:
            photo.order = int(new_order)
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Urutan harus berupa angka.'}, status=400)
        photo.save(update_fields=["order"])
    return JsonResponse({"ok": True})


@require_POST
def theme_preference_view(request):
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Payload tidak valid.'}, status=400)

    mode = payload.get('mode')
    accent = payload.get('accent')
    valid_modes = {choice.value for choice in UserThemePreference.Mode}
    valid_accents = {choice.value for choice in UserThemePreference.Accent}

    if mode not in valid_modes or accent not in valid_accents:
        return JsonResponse({'ok': False, 'error': 'Pilihan tema tidak valid.'}, status=400)

    preference, _ = UserThemePreference.objects.update_or_create(
        user=request.user,
        defaults={'mode': mode, 'accent': accent},
    )
    # Segarkan cache tema di sesi agar context processor tidak query ulang.
    request.session[THEME_SESSION_KEY] = {'mode': preference.mode, 'accent': preference.accent}

    return JsonResponse({
        'ok': True,
        'mode': preference.mode,
        'accent': preference.accent,
    })


def payment_order_summary(request, rental_id):
    """Ringkasan order untuk form Order payment (sisa, total, dibayar)."""
    if not (request.user.has_perm('rentals.add_payment') or request.user.has_perm('rentals.change_payment')):
        return JsonResponse({'ok': False, 'error': 'Tidak diizinkan.'}, status=403)

    rental = get_object_or_404(
        Rental.objects.select_related('customer', 'vehicle').prefetch_related('payments'),
        pk=rental_id,
    )
    start = timezone.localtime(rental.start_at) if rental.start_at else None
    end_at = rental.returned_at or rental.expected_return_at
    end = timezone.localtime(end_at) if end_at else None
    period = ''
    if start and end:
        period = f'{start:%d %b %Y} - {end:%d %b %Y}'

    return JsonResponse({
        'ok': True,
        'invoice_number': rental.invoice_number,
        'customer': str(rental.customer),
        'vehicle': f'{rental.vehicle.plate_number} - {rental.vehicle.brand} {rental.vehicle.model}',
        'period': period,
        'status': rental.status,
        'status_label': rental.get_status_display(),
        'total': int(rental.total_amount),
        'paid': int(rental.paid_amount),
        'remaining': int(rental.remaining_amount),
    })


def _get_urls():
    urls = admin.AdminSite.get_urls(admin.site)
    my_urls = [
        path('rentals/booking-calendar/', admin.site.admin_view(booking_calendar), name='rental_booking_calendar'),
        path('rentals/booking-calendar/events/', admin.site.admin_view(booking_calendar_events), name='rental_booking_calendar_events'),
        path('rentals/booking-calendar/reschedule/', admin.site.admin_view(booking_calendar_reschedule), name='rental_booking_calendar_reschedule'),
        path('rentals/financial-report/', admin.site.admin_view(financial_report), name='rental_financial_report'),
        path('rentals/financial-report/export/', admin.site.admin_view(financial_report_csv), name='rental_financial_report_export'),
        path('rentals/vehicle/<int:vehicle_id>/photos/upload/', admin.site.admin_view(vehicle_photo_upload), name='vehicle_photo_upload'),
        path('rentals/vehicle/<int:vehicle_id>/photos/<int:photo_id>/delete/', admin.site.admin_view(vehicle_photo_delete), name='vehicle_photo_delete'),
        path('rentals/vehicle/<int:vehicle_id>/photos/<int:photo_id>/order/', admin.site.admin_view(vehicle_photo_update_order), name='vehicle_photo_update_order'),
        path('rentals/theme-preference/', admin.site.admin_view(theme_preference_view), name='rental_theme_preference'),
        path('rentals/rental/<int:rental_id>/payment-summary/', admin.site.admin_view(payment_order_summary), name='rental_payment_order_summary'),
    ]
    return my_urls + urls

admin.site.get_urls = _get_urls
