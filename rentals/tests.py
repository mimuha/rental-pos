import json
from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.test.client import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .admin import RentalAdmin, rental_admin_app_index
from .dashboard import (
    apply_rental_menu_groups, get_attention_items, get_dashboard_context,
    get_money_series, get_unpaid_completed_rentals, group_rental_menu,
)
from .forms import RupiahField, RupiahWidget
from .middleware import LoginRateLimitMiddleware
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


class RentalInvoiceNumberTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-001',
            phone_number='08123456789',
            address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category,
            plate_number='B2702SED',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.user = get_user_model().objects.create_superuser(
            username='testadmin',
            email='test@example.com',
            password='password123',
        )

    def create_rental(self, invoice_number='', start_at=None):
        if start_at is None:
            start_at = timezone.datetime(2026, 5, 24, 7, 13, tzinfo=timezone.get_current_timezone())
        return Rental.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            invoice_number=invoice_number,
            start_at=start_at,
            expected_return_at=start_at + timedelta(days=1),
            start_odometer=1000,
            daily_rate=Decimal('150000.00'),
        )

    def test_auto_invoice_number_continues_existing_sequence(self):
        self.create_rental(invoice_number='order-rental-2026-001')

        rental = self.create_rental(start_at=timezone.datetime(2026, 5, 26, 7, 13, tzinfo=timezone.get_current_timezone()))

        self.assertEqual(rental.invoice_number, 'order-rental-2026-002')

    def test_auto_invoice_number_can_exceed_three_digits(self):
        self.create_rental(invoice_number='order-rental-2026-999')

        rental = self.create_rental(start_at=timezone.datetime(2026, 5, 26, 7, 13, tzinfo=timezone.get_current_timezone()))

        self.assertEqual(rental.invoice_number, 'order-rental-2026-1000')

    def test_rental_status_defaults_to_draft(self):
        rental = self.create_rental()

        self.assertEqual(rental.status, Rental.Status.DRAFT)

    def test_admin_activate_button_changes_draft_to_active(self):
        rental = self.create_rental()
        request = self.build_admin_post_request({'_activate_rental': '1'})

        RentalAdmin(Rental, AdminSite()).response_change(request, rental)
        rental.refresh_from_db()

        self.assertEqual(rental.status, Rental.Status.ACTIVE)

    def test_admin_complete_button_changes_active_to_completed(self):
        rental = self.create_rental()
        rental.status = Rental.Status.ACTIVE
        rental.save(update_fields=['status', 'updated_at'])
        request = self.build_admin_post_request({'_complete_rental': '1'})

        RentalAdmin(Rental, AdminSite()).response_change(request, rental)
        rental.refresh_from_db()

        self.assertEqual(rental.status, Rental.Status.COMPLETED)

    def build_admin_post_request(self, data):
        request = RequestFactory().post('/admin/rentals/rental/1/change/', data)
        request.user = self.user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request


class VehicleMaintenanceTests(TestCase):
    def setUp(self):
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category,
            plate_number='D1234ABC',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=25000,
        )
        self.maintenance_category = MaintenanceCategory.objects.get(name='Penggantian oli')
        self.vendor = MaintenanceVendor.objects.create(
            name='Bengkel Maju Jaya',
            phone_number='022123456',
        )

    def test_create_vehicle_maintenance_with_cost_and_vendor(self):
        maintenance = VehicleMaintenance.objects.create(
            vehicle=self.vehicle,
            category=self.maintenance_category,
            vendor=self.vendor,
            odometer=25200,
            issue_description='Ganti oli mesin rutin.',
            parts_replaced='Oli mesin 4 liter, filter oli',
            total_cost=Decimal('450000.00'),
        )

        self.assertEqual(maintenance.status, VehicleMaintenance.Status.COMPLETED)
        self.assertEqual(maintenance.total_cost, Decimal('450000.00'))
        self.assertEqual(maintenance.vendor.name, 'Bengkel Maju Jaya')


class OtherExpenseTests(TestCase):
    def test_create_other_expense_with_type_and_cost(self):
        expense_type = ExpenseType.objects.get(name='Alat kerja kantor')
        expense = OtherExpense.objects.create(
            expense_type=expense_type,
            payee='Toko ATK Bandung',
            description='Pembelian printer dan kertas A4.',
            total_cost=Decimal('750000.00'),
        )

        self.assertEqual(expense.status, OtherExpense.Status.COMPLETED)
        self.assertEqual(expense.total_cost, Decimal('750000.00'))
        self.assertEqual(expense.expense_type.name, 'Alat kerja kantor')


class RentalMenuGroupTests(TestCase):
    def test_group_rental_menu_orders_models_by_section(self):
        models = [
            {'object_name': 'Payment', 'name': 'Order payment'},
            {'object_name': 'MaintenanceVendor', 'name': 'Daftar bengkel'},
            {'object_name': 'OtherExpense', 'name': 'Kas kecil'},
            {'object_name': 'Rental', 'name': 'Order rental'},
        ]
        groups = group_rental_menu(models)

        self.assertEqual([group['title'] for group in groups], ['Master Data', 'Transaksi', 'Keuangan'])
        self.assertEqual(groups[0]['models'][0]['name'], 'Daftar bengkel')
        self.assertEqual(groups[1]['models'][0]['name'], 'Order rental')
        self.assertEqual(groups[1]['models'][1]['name'], 'Order payment')
        self.assertEqual(groups[2]['models'][0]['name'], 'Kas kecil')

    def test_apply_rental_menu_groups_updates_rentals_app(self):
        app_list = [
            {
                'app_label': 'auth',
                'models': [{'object_name': 'User', 'name': 'Pengguna'}],
            },
            {
                'app_label': 'rentals',
                'models': [
                    {'object_name': 'Vehicle', 'name': 'Daftar kendaraan'},
                    {'object_name': 'OtherExpense', 'name': 'Kas kecil'},
                ],
            },
        ]
        apply_rental_menu_groups(app_list)

        self.assertNotIn('menu_groups', app_list[0])
        self.assertEqual(len(app_list[1]['menu_groups']), 3)
        self.assertEqual(app_list[1]['menu_groups'][0]['title'], 'Master Data')
        self.assertEqual(app_list[1]['menu_groups'][1]['title'], 'Transaksi')
        self.assertEqual(app_list[1]['menu_groups'][2]['title'], 'Keuangan')
        self.assertEqual(
            app_list[1]['menu_groups'][1]['models'][0]['object_name'],
            'bookingcalendar',
        )
        self.assertEqual(
            app_list[1]['menu_groups'][2]['models'][-1]['object_name'],
            'financialreport',
        )

    def test_rental_admin_each_context_applies_menu_groups_to_available_apps(self):
        User = get_user_model()
        request = RequestFactory().get('/admin/')
        request.user = User.objects.create_superuser(
            username='admin_user',
            email='admin@example.com',
            password='password123',
        )
        context = admin.site.each_context(request)
        rentals_app = next((app for app in context['available_apps'] if app['app_label'] == 'rentals'), None)

        self.assertIsNotNone(rentals_app)
        self.assertIn('menu_groups', rentals_app)
        self.assertEqual(rentals_app['menu_groups'][0]['title'], 'Master Data')


@override_settings(DASHBOARD_CACHE_SECONDS=0)
class DashboardContextTests(TestCase):
    def setUp(self):
        cache.clear()
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category,
            plate_number='B2702SED',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.maintenance_category = MaintenanceCategory.objects.get(name='Penggantian oli')
        self.vendor = MaintenanceVendor.objects.create(name='Bengkel Maju Jaya')

    def test_dashboard_sums_income_and_expenses_for_selected_month(self):
        customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-002',
            phone_number='08123456789',
            address='Bandung',
        )
        start_at = timezone.datetime(2026, 4, 10, 8, 0, tzinfo=timezone.get_current_timezone())
        rental = Rental.objects.create(
            customer=customer,
            vehicle=self.vehicle,
            start_at=start_at,
            expected_return_at=start_at + timedelta(days=1),
            start_odometer=1000,
            daily_rate=Decimal('150000.00'),
        )
        Payment.objects.create(
            rental=rental,
            payment_date=timezone.datetime(2026, 4, 15, 10, 0, tzinfo=timezone.get_current_timezone()),
            method=Payment.Method.CASH,
            amount=Decimal('300000.00'),
        )
        VehicleMaintenance.objects.create(
            vehicle=self.vehicle,
            category=self.maintenance_category,
            vendor=self.vendor,
            maintenance_date=timezone.datetime(2026, 4, 20, 9, 0, tzinfo=timezone.get_current_timezone()),
            issue_description='Service rutin',
            total_cost=Decimal('450000.00'),
        )

        request = RequestFactory().get('/admin/', {'period': '2026-04'})
        context = get_dashboard_context(request)

        self.assertEqual(context['selected_period'], '2026-04')
        self.assertEqual(context['selected_period_label'], 'April 2026')
        self.assertEqual(context['monthly_income'], 'Rp 300rb')
        self.assertEqual(context['monthly_expenses'], 'Rp 450rb')

    def test_dashboard_includes_other_expenses_in_monthly_total(self):
        VehicleMaintenance.objects.create(
            vehicle=self.vehicle,
            category=self.maintenance_category,
            vendor=self.vendor,
            maintenance_date=timezone.datetime(2026, 4, 20, 9, 0, tzinfo=timezone.get_current_timezone()),
            issue_description='Service rutin',
            total_cost=Decimal('450000.00'),
        )
        expense_type = ExpenseType.objects.get(name='Pajak kendaraan')
        OtherExpense.objects.create(
            expense_type=expense_type,
            expense_date=timezone.datetime(2026, 4, 5, 9, 0, tzinfo=timezone.get_current_timezone()),
            description='Pajak tahunan mobil rental.',
            total_cost=Decimal('250000.00'),
        )

        request = RequestFactory().get('/admin/', {'period': '2026-04'})
        context = get_dashboard_context(request)

        self.assertEqual(context['monthly_expenses'], 'Rp 700rb')

    def test_rentals_app_index_redirects_to_admin_home(self):
        request = RequestFactory().get('/admin/rentals/', {'period': '2026-05'})
        response = rental_admin_app_index(request, 'rentals')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/admin/?period=2026-05')


class RentalSignalConsistencyTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-SIGNAL',
            phone_number='08123456789',
            address='Bandung',
        )
        self.category = VehicleCategory.objects.create(name='MPV Signal')
        self.vehicle = Vehicle.objects.create(
            category=self.category,
            plate_number='B9001SIG',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.start_at = timezone.make_aware(datetime(2026, 5, 24, 7, 0))

    def create_rental(self, **kwargs):
        defaults = {
            'customer': self.customer,
            'vehicle': self.vehicle,
            'start_at': self.start_at,
            'expected_return_at': self.start_at + timedelta(days=1),
            'start_odometer': 1000,
            'daily_rate': Decimal('150000.00'),
        }
        defaults.update(kwargs)
        return Rental.objects.create(**defaults)

    def linked_expense(self, rental):
        return OtherExpense.objects.filter(
            rental=rental,
            expense_type__name='Biaya Operasional Perjalanan',
        ).first()

    def test_update_fields_excluding_fee_does_not_create_expense(self):
        rental = self.create_rental()
        rental.additional_fee = Decimal('75000.00')

        rental.save(update_fields=['status', 'updated_at'])
        rental.refresh_from_db()

        self.assertEqual(rental.additional_fee, Decimal('0.00'))
        self.assertIsNone(self.linked_expense(rental))

    def test_update_fields_including_fee_keeps_expense_in_sync(self):
        rental = self.create_rental()
        rental.additional_fee = Decimal('75000.00')
        rental.save(update_fields=['additional_fee', 'updated_at'])

        expense = self.linked_expense(rental)
        self.assertIsNotNone(expense)
        self.assertEqual(expense.total_cost, Decimal('75000.00'))

        rental.additional_fee = Decimal('125000.00')
        rental.save(update_fields=['additional_fee', 'updated_at'])
        expense.refresh_from_db()
        self.assertEqual(expense.total_cost, Decimal('125000.00'))

        rental.additional_fee = Decimal('0.00')
        rental.save(update_fields=['additional_fee', 'updated_at'])
        self.assertIsNone(self.linked_expense(rental))

    def test_created_active_rental_syncs_vehicle_and_expense(self):
        rental = self.create_rental(
            status=Rental.Status.ACTIVE,
            additional_fee=Decimal('50000.00'),
        )

        self.vehicle.refresh_from_db()
        expense = self.linked_expense(rental)
        self.assertEqual(self.vehicle.status, Vehicle.Status.RENTED)
        self.assertIsNotNone(expense)
        self.assertEqual(expense.status, OtherExpense.Status.IN_PROGRESS)


class VehiclePhotoModelTests(TestCase):
    def test_vehicle_photo_table_is_available(self):
        category = VehicleCategory.objects.create(name='MPV Photo')
        vehicle = Vehicle.objects.create(
            category=category,
            plate_number='B9002PHT',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )

        photo = VehiclePhoto.objects.create(
            vehicle=vehicle,
            url='https://example.com/photo.jpg',
            order=1,
        )

        self.assertEqual(VehiclePhoto.objects.filter(vehicle=vehicle).count(), 1)
        self.assertEqual(photo.order, 1)


@override_settings(SECURE_SSL_REDIRECT=False)
class BookingCalendarRescheduleTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username='reschedule_admin',
            email='reschedule@example.com',
            password='password123',
        )
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-RESCHEDULE',
            phone_number='08123456789',
            address='Bandung',
        )
        self.category = VehicleCategory.objects.create(name='MPV Reschedule')
        self.vehicle = Vehicle.objects.create(
            category=self.category,
            plate_number='B9003RSC',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.url = reverse('admin:rental_booking_calendar_reschedule')

    def create_rental(self, start_at):
        return Rental.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            start_at=start_at,
            expected_return_at=start_at + timedelta(days=1),
            start_odometer=1000,
            daily_rate=Decimal('150000.00'),
        )

    def reschedule(self, rental, new_date):
        return self.client.post(
            self.url,
            data=json.dumps({
                'event_id': f'rental-{rental.pk}',
                'start': new_date,
            }),
            content_type='application/json',
        )

    def test_reschedule_preserves_midnight_start_time(self):
        rental = self.create_rental(timezone.make_aware(datetime(2026, 5, 24, 0, 0)))

        response = self.reschedule(rental, '2026-06-01')
        rental.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(timezone.localtime(rental.start_at).time(), time(0, 0))
        self.assertEqual(
            rental.expected_return_at - rental.start_at,
            timedelta(days=1),
        )

    def test_reschedule_handles_nonexistent_dst_time(self):
        tz = ZoneInfo('America/New_York')
        with timezone.override(tz):
            rental = self.create_rental(datetime(2026, 3, 1, 2, 30, tzinfo=tz))

            response = self.reschedule(rental, '2026-03-08')
            rental.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        local_start = rental.start_at.astimezone(tz)
        self.assertEqual((local_start.hour, local_start.minute), (3, 0))

    def test_reschedule_handles_ambiguous_dst_time(self):
        tz = ZoneInfo('America/New_York')
        with timezone.override(tz):
            rental = self.create_rental(datetime(2026, 10, 1, 1, 30, tzinfo=tz))

            response = self.reschedule(rental, '2026-11-01')
            rental.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        local_start = rental.start_at.astimezone(tz)
        self.assertEqual((local_start.hour, local_start.minute), (1, 30))
        self.assertEqual(local_start.fold, 0)


    def test_reschedule_rejects_non_numeric_event_id(self):
        response = self.client.post(
            self.url,
            data=json.dumps({
                'event_id': 'rental-abc',
                'start': '2026-06-01',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['ok'])

    def test_reschedule_rejects_cancelled_rental(self):
        rental = self.create_rental(timezone.make_aware(datetime(2026, 5, 24, 7, 0)))
        rental.status = Rental.Status.CANCELLED
        rental.save(update_fields=['status', 'updated_at'])

        response = self.reschedule(rental, '2026-06-01')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['ok'])


class RentalCancellationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username='cancel_admin',
            email='cancel@example.com',
            password='password123',
        )
        self.customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-CANCEL',
            phone_number='08123456789',
            address='Bandung',
        )
        self.category = VehicleCategory.objects.create(name='MPV Cancel')
        self.vehicle = Vehicle.objects.create(
            category=self.category,
            plate_number='B9004CNL',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.start_at = timezone.make_aware(datetime(2026, 7, 1, 9, 0))

    def create_rental(self, start_at=None, **kwargs):
        if start_at is None:
            start_at = self.start_at
        defaults = {
            'customer': self.customer,
            'vehicle': self.vehicle,
            'start_at': start_at,
            'expected_return_at': start_at + timedelta(days=1),
            'start_odometer': 1000,
            'daily_rate': Decimal('150000.00'),
        }
        defaults.update(kwargs)
        return Rental.objects.create(**defaults)

    def linked_expense(self, rental):
        return OtherExpense.objects.filter(
            rental=rental,
            expense_type__name='Biaya Operasional Perjalanan',
        ).first()

    def build_admin_post_request(self, data):
        request = RequestFactory().post('/admin/rentals/rental/1/change/', data)
        request.user = self.user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_cancelled_rental_releases_vehicle_and_expenses(self):
        rental = self.create_rental(
            status=Rental.Status.ACTIVE,
            additional_fee=Decimal('50000.00'),
        )
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.RENTED)

        rental.status = Rental.Status.CANCELLED
        rental.save(update_fields=['status', 'updated_at'])

        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.AVAILABLE)
        self.assertEqual(self.linked_expense(rental).status, OtherExpense.Status.CANCELLED)

    def test_admin_cancel_button_cancels_active_rental(self):
        rental = self.create_rental(status=Rental.Status.ACTIVE)
        request = self.build_admin_post_request({'_cancel_rental': '1'})

        RentalAdmin(Rental, AdminSite()).response_change(request, rental)
        rental.refresh_from_db()

        self.assertEqual(rental.status, Rental.Status.CANCELLED)

    def test_delete_allowed_only_for_draft_rentals(self):
        model_admin = RentalAdmin(Rental, AdminSite())
        request = RequestFactory().get('/admin/')
        request.user = self.user
        draft = self.create_rental(
            start_at=self.start_at,
            status=Rental.Status.DRAFT,
        )
        active = self.create_rental(
            start_at=self.start_at + timedelta(days=5),
            status=Rental.Status.ACTIVE,
        )

        self.assertTrue(model_admin.has_delete_permission(request, draft))
        self.assertFalse(model_admin.has_delete_permission(request, active))


@override_settings(SECURE_SSL_REDIRECT=False)
class RentalDraftOverlapTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username='draft_admin',
            email='draft@example.com',
            password='password123',
        )
        self.customer = Customer.objects.create(
            full_name='Atep Tatang',
            identity_number='ID-DRAFT',
            phone_number='08123456789',
            address='Bandung',
        )
        self.category = VehicleCategory.objects.create(name='MPV Draft')
        self.vehicle = Vehicle.objects.create(
            category=self.category,
            plate_number='B9005DRF',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('150000.00'),
            odometer=1000,
        )
        self.start_at = timezone.make_aware(datetime(2026, 8, 1, 9, 0))

    def create_rental(self, start_at=None, **kwargs):
        if start_at is None:
            start_at = self.start_at
        defaults = {
            'customer': self.customer,
            'vehicle': self.vehicle,
            'start_at': start_at,
            'expected_return_at': start_at + timedelta(days=2),
            'start_odometer': 1000,
            'daily_rate': Decimal('150000.00'),
        }
        defaults.update(kwargs)
        return Rental.objects.create(**defaults)

    def test_active_rental_can_be_created_over_a_draft(self):
        self.create_rental(status=Rental.Status.DRAFT)

        rental = self.create_rental(status=Rental.Status.ACTIVE)

        self.assertEqual(rental.status, Rental.Status.ACTIVE)

    def test_drafts_do_not_block_each_other(self):
        self.create_rental(status=Rental.Status.DRAFT)
        second = self.create_rental(status=Rental.Status.DRAFT)

        self.assertEqual(second.status, Rental.Status.DRAFT)

    def test_draft_cannot_overlap_a_confirmed_rental(self):
        self.create_rental(status=Rental.Status.ACTIVE)

        with self.assertRaises(ValidationError):
            self.create_rental(status=Rental.Status.DRAFT)

    def test_draft_calendar_is_not_marked_busy(self):
        draft = self.create_rental(status=Rental.Status.DRAFT)
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('admin:rental_booking_calendar_events'),
            {'start': '2026-08-01', 'end': '2026-08-05'},
        )
        events = response.json()

        self.assertTrue(any(event['id'] == f'rental-{draft.pk}' for event in events))
        self.assertTrue(any(
            event['id'].startswith(f'available-{self.vehicle.pk}-')
            for event in events
        ))

    def test_activating_conflicting_draft_keeps_it_as_draft(self):
        draft = self.create_rental(status=Rental.Status.DRAFT)
        self.create_rental(status=Rental.Status.ACTIVE)

        request = RequestFactory().post('/admin/rentals/rental/1/change/', {'_activate_rental': '1'})
        request.user = self.user
        request.session = {}
        request._messages = FallbackStorage(request)

        RentalAdmin(Rental, AdminSite()).response_change(request, draft)
        draft.refresh_from_db()

        self.assertEqual(draft.status, Rental.Status.DRAFT)


class RupiahFieldTests(TestCase):
    def test_clean_accepts_indonesian_format(self):
        field = RupiahField(max_digits=12, decimal_places=2)

        self.assertEqual(field.clean('1.500.000'), Decimal('1500000'))
        self.assertEqual(field.clean('1.500.000,50'), Decimal('1500000.50'))
        self.assertEqual(field.clean('Rp 2.000.000'), Decimal('2000000'))

    def test_clean_accepts_legacy_decimal_format(self):
        field = RupiahField(max_digits=12, decimal_places=2)

        self.assertEqual(field.clean('1500.50'), Decimal('1500.50'))

    def test_clean_rejects_invalid_value(self):
        field = RupiahField(max_digits=12, decimal_places=2)

        with self.assertRaises(ValidationError):
            field.clean('abc')

    def test_widget_formats_currency_without_trailing_zeroes(self):
        widget = RupiahWidget()

        self.assertEqual(widget.format_value(Decimal('1500000')), '1.500.000')
        self.assertEqual(widget.format_value(Decimal('1500000.50')), '1.500.000,50')

    def test_rental_money_field_uses_rupiah_field(self):
        request = RequestFactory().get('/admin/')
        form_field = RentalAdmin(Rental, AdminSite()).formfield_for_dbfield(
            Rental._meta.get_field('daily_rate'),
            request,
        )

        self.assertIsInstance(form_field, RupiahField)


class LoginRateLimitMiddlewareTests(TestCase):
    def setUp(self):
        cache.clear()

    def build_request(self, remote_addr, forwarded_for=None):
        meta = {'REMOTE_ADDR': remote_addr}
        if forwarded_for is not None:
            meta['HTTP_X_FORWARDED_FOR'] = forwarded_for
        return RequestFactory().post('/admin/login/', **meta)

    def call_middleware(self, request):
        middleware = LoginRateLimitMiddleware(lambda req: HttpResponse(status=200))
        return middleware(request)

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_x_forwarded_for_spoofing_does_not_bypass_limit(self):
        for index in range(5):
            self.call_middleware(
                self.build_request('10.0.0.5', f'198.51.100.{index}')
            )

        response = self.call_middleware(
            self.build_request('10.0.0.5', '203.0.113.99')
        )

        self.assertEqual(response.status_code, 429)

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_trusted_proxy_uses_client_ip_from_forwarded_header(self):
        for _ in range(5):
            self.call_middleware(
                self.build_request('10.0.0.6', '203.0.113.10')
            )

        response = self.call_middleware(
            self.build_request('10.0.0.6', '203.0.113.11')
        )

        self.assertEqual(response.status_code, 200)


@override_settings(SECURE_SSL_REDIRECT=False)
class ThemePreferenceTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username='theme_admin',
            email='theme@example.com',
            password='password123',
        )

    def test_default_preference(self):
        preference = UserThemePreference.objects.create(user=self.user)

        self.assertEqual(preference.mode, UserThemePreference.Mode.AUTO)
        self.assertEqual(preference.accent, UserThemePreference.Accent.PURPLE)

    def test_endpoint_saves_preference(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('admin:rental_theme_preference'),
            data=json.dumps({'mode': 'dark', 'accent': 'orange'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        preference = UserThemePreference.objects.get(user=self.user)
        self.assertEqual(preference.mode, UserThemePreference.Mode.DARK)
        self.assertEqual(preference.accent, UserThemePreference.Accent.ORANGE)

    def test_endpoint_saves_gray_accent(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('admin:rental_theme_preference'),
            data=json.dumps({'mode': 'light', 'accent': 'gray'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        preference = UserThemePreference.objects.get(user=self.user)
        self.assertEqual(preference.accent, UserThemePreference.Accent.GRAY)

    def test_endpoint_rejects_invalid_choice(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('admin:rental_theme_preference'),
            data=json.dumps({'mode': 'neon', 'accent': 'orange'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(UserThemePreference.objects.filter(user=self.user).exists())

    def test_context_processor_returns_saved_preference(self):
        from .context_processors import theme_preference

        request = RequestFactory().get('/admin/')
        request.user = self.user

        self.assertEqual(theme_preference(request)['theme_mode'], 'auto')

        UserThemePreference.objects.create(
            user=self.user,
            mode=UserThemePreference.Mode.DARK,
            accent=UserThemePreference.Accent.ORANGE,
        )
        context = theme_preference(request)

        self.assertEqual(context['theme_mode'], 'dark')
        self.assertEqual(context['theme_accent'], 'orange')

    def test_admin_page_renders_saved_theme(self):
        UserThemePreference.objects.create(
            user=self.user,
            mode=UserThemePreference.Mode.DARK,
            accent=UserThemePreference.Accent.ORANGE,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:index'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-theme="dark"')
        self.assertContains(response, 'data-accent="orange"')
        self.assertContains(response, 'rental-theme-settings')
        self.assertContains(response, 'gitlab_theme.css')


@override_settings(SECURE_SSL_REDIRECT=False, DASHBOARD_CACHE_SECONDS=0)
class AdminQueryBudgetTests(TestCase):
    """Menjaga optimasi N+1 dan round trip admin agar tidak regresi."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='budget_admin',
            email='budget@example.com',
            password='password123',
        )
        self.customer = Customer.objects.create(
            full_name='Budi Budget',
            identity_number='ID-BUDGET',
            phone_number='08120000000',
            address='Jakarta',
        )
        category = VehicleCategory.objects.create(name='SUV')
        start = timezone.now().replace(microsecond=0) + timedelta(days=10)
        self.rentals = []
        for index in range(5):
            vehicle = Vehicle.objects.create(
                category=category,
                plate_number=f'B100{index}BD',
                brand='Toyota',
                model='Rush',
                year=2024,
                transmission=Vehicle.Transmission.AUTOMATIC,
                fuel_type=Vehicle.FuelType.GASOLINE,
                daily_rate=Decimal('200000.00'),
                odometer=1000,
            )
            rental = Rental.objects.create(
                customer=self.customer,
                vehicle=vehicle,
                start_at=start + timedelta(days=index * 3),
                expected_return_at=start + timedelta(days=index * 3 + 2),
                start_odometer=1000,
                daily_rate=Decimal('200000.00'),
                status=Rental.Status.COMPLETED,
            )
            for _ in range(2):
                Payment.objects.create(
                    rental=rental,
                    method=Payment.Method.CASH,
                    amount=Decimal('100000.00'),
                )
            self.rentals.append(rental)

    def _captured_sql(self, url):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return [query['sql'].lower() for query in captured.captured_queries]

    def test_rental_changelist_prefetches_payments(self):
        self.client.force_login(self.user)

        sql = self._captured_sql(reverse('admin:rentals_rental_changelist'))

        payment_queries = [query for query in sql if 'from "rentals_payment"' in query]
        self.assertLessEqual(
            len(payment_queries),
            1,
            f'Changelist Rental melakukan {len(payment_queries)} query pembayaran (N+1).',
        )

    def test_payment_changelist_avoids_customer_n_plus_one(self):
        self.client.force_login(self.user)

        sql = self._captured_sql(reverse('admin:rentals_payment_changelist'))

        customer_queries = [query for query in sql if 'from "rentals_customer"' in query]
        self.assertLessEqual(
            len(customer_queries),
            1,
            f'Changelist Payment melakukan {len(customer_queries)} query pelanggan (N+1).',
        )

    def test_dashboard_counts_vehicles_in_single_query(self):
        self.client.force_login(self.user)

        sql = self._captured_sql(reverse('admin:index'))

        count_queries = [
            query for query in sql
            if 'count(' in query and 'rentals_vehicle' in query
        ]
        self.assertLessEqual(
            len(count_queries),
            1,
            f'Dashboard menghitung kendaraan lewat {len(count_queries)} query.',
        )

    def test_status_only_save_does_not_lock_vehicle(self):
        rental = self.rentals[0]
        rental.status = Rental.Status.CANCELLED

        with CaptureQueriesContext(connection) as captured:
            rental.save(update_fields=['status', 'updated_at'])

        rental.refresh_from_db()
        self.assertEqual(rental.status, Rental.Status.CANCELLED)

        sql = ' '.join(query['sql'].lower() for query in captured.captured_queries)
        self.assertNotIn('for update', sql)

    def test_rental_add_form_uses_autocomplete(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:rentals_rental_add'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'admin-autocomplete')

    def test_payment_add_form_uses_autocomplete(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:rentals_payment_add'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'admin-autocomplete')

    def test_rental_search_by_customer_name(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('admin:rentals_rental_changelist'),
            {'q': 'Budi Budget'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.rentals[0].invoice_number)


class _BrokenCache:
    """Meniru cache yang tidak bisa dihubungi (Redis mati/kuota habis)."""

    def get(self, *args, **kwargs):
        raise RuntimeError('redis tidak dapat dihubungi')

    def set(self, *args, **kwargs):
        raise RuntimeError('redis tidak dapat dihubungi')

    def delete(self, *args, **kwargs):
        raise RuntimeError('redis tidak dapat dihubungi')


@override_settings(SECURE_SSL_REDIRECT=False, DASHBOARD_CACHE_SECONDS=60)
class CacheResilienceTests(TestCase):
    """Cache bermasalah tidak boleh menjatuhkan halaman admin."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='cache_admin',
            email='cache@example.com',
            password='password123',
        )

    def test_dashboard_still_renders_when_cache_fails(self):
        self.client.force_login(self.user)

        with mock.patch('rentals.cache_utils.cache', _BrokenCache()):
            response = self.client.get(reverse('admin:index'))

        self.assertEqual(response.status_code, 200)

    def test_login_rate_limit_fails_open_when_cache_fails(self):
        request = RequestFactory().post('/admin/login/')
        request.META['REMOTE_ADDR'] = '10.0.0.9'
        middleware = LoginRateLimitMiddleware(lambda req: HttpResponse(status=200))

        with mock.patch('rentals.cache_utils.cache', _BrokenCache()):
            for _ in range(8):
                response = middleware(request)

        self.assertEqual(response.status_code, 200)


class RentalRupiahRoundingTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            full_name='Nurhayati',
            identity_number='ID-ROUND',
            phone_number='08123456780',
            address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category,
            plate_number='B9999RND',
            brand='Toyota',
            model='Avanza',
            year=2024,
            transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('116666.66'),
            odometer=1000,
        )

    def make_rental(self, **extra):
        start_at = timezone.datetime(2026, 10, 1, 9, 0, tzinfo=timezone.get_current_timezone())
        return Rental(
            customer=self.customer,
            vehicle=self.vehicle,
            daily_rate=Decimal('116666.66'),
            start_odometer=1000,
            start_at=start_at,
            expected_return_at=start_at + timedelta(days=30),
            **extra,
        )

    def test_total_amount_rounded_to_whole_rupiah(self):
        rental = self.make_rental()

        self.assertEqual(rental.subtotal, Decimal('3499999.80'))
        self.assertEqual(rental.total_amount, Decimal('3500000'))

    def test_total_amount_rounds_half_up(self):
        rental = self.make_rental(additional_fee=Decimal('0.70'))

        self.assertEqual(rental.total_amount, Decimal('3500001'))

    def test_remaining_amount_not_negative_after_rounding(self):
        rental = self.make_rental()
        rental.save()
        Payment.objects.create(
            rental=rental,
            method=Payment.Method.CASH,
            amount=Decimal('3499999.82'),
        )

        self.assertEqual(rental.remaining_amount, Decimal('0'))

    def test_remaining_amount_clamped_when_overpaid(self):
        rental = self.make_rental()
        rental.save()
        Payment.objects.create(
            rental=rental,
            method=Payment.Method.CASH,
            amount=Decimal('4000000'),
        )

        self.assertEqual(rental.remaining_amount, Decimal('0'))

    def test_remaining_amount_for_partial_payment(self):
        rental = self.make_rental()
        rental.save()
        Payment.objects.create(
            rental=rental,
            method=Payment.Method.CASH,
            amount=Decimal('2000000'),
        )

        self.assertEqual(rental.remaining_amount, Decimal('1500000'))


class DashboardUxTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='ux_admin', email='ux@example.com', password='password123',
        )
        self.customer = Customer.objects.create(
            full_name='Nurhayati', identity_number='ID-UX',
            phone_number='08120000001', address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category, plate_number='B1UX', brand='Toyota', model='Avanza',
            year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=1,
        )

    def test_format_rupiah_drops_zero_decimals(self):
        from .admin import format_rupiah

        self.assertEqual(format_rupiah(Decimal('3500000.00')), 'Rp3.500.000')
        self.assertEqual(format_rupiah(Decimal('1500.50')), 'Rp1.500,50')

    def test_overpaid_amount_reported_separately(self):
        start = timezone.now() - timedelta(days=3)
        rental = Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=start + timedelta(days=1), start_odometer=1,
            daily_rate=Decimal('100000'),
        )
        Payment.objects.create(rental=rental, method=Payment.Method.CASH, amount=Decimal('150000'))

        self.assertEqual(rental.remaining_amount, Decimal('0'))
        self.assertEqual(rental.overpaid_amount, Decimal('50000'))

    def test_dashboard_lists_overdue_and_unpaid_active_rentals(self):
        start = timezone.now() - timedelta(days=3)
        rental = Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=start + timedelta(days=1), start_odometer=1,
            daily_rate=Decimal('100000'), status=Rental.Status.ACTIVE,
        )
        context = get_dashboard_context(RequestFactory().get('/admin/'))

        attention = context['attention']
        self.assertEqual(attention['overdue_count'], 1)
        self.assertEqual(attention['unpaid_count'], 1)
        self.assertIn(rental.invoice_number, attention['overdue'][0]['title'])

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_dashboard_renders_attention_and_deduped_actions(self):
        from django.contrib.admin.models import CHANGE, LogEntry
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get_for_model(Customer)
        for _ in range(3):
            LogEntry.objects.create(
                user=self.user, content_type=content_type,
                object_id=str(self.customer.pk), object_repr='Nurhayati',
                action_flag=CHANGE,
            )
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:index'))

        self.assertContains(response, 'Perlu perhatian')
        self.assertEqual(len(response.context['recent_actions']), 1)


class SingleActiveRentalPerVehicleTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            full_name='Nurhayati', identity_number='ID-ACT',
            phone_number='08120000002', address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category, plate_number='B1ACT', brand='Toyota', model='Avanza',
            year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=1,
        )
        self.start = timezone.now().replace(microsecond=0)

    def make_rental(self, offset_days, status):
        start_at = self.start + timedelta(days=offset_days)
        return Rental(
            customer=self.customer, vehicle=self.vehicle, start_at=start_at,
            expected_return_at=start_at + timedelta(days=1), start_odometer=1,
            daily_rate=Decimal('100000'), status=status,
        )

    def test_second_active_rental_on_same_vehicle_is_rejected(self):
        first = self.make_rental(0, Rental.Status.ACTIVE)
        first.save()

        second = self.make_rental(10, Rental.Status.ACTIVE)
        with self.assertRaises(ValidationError) as ctx:
            second.save()

        self.assertIn(first.invoice_number, str(ctx.exception))

    def test_draft_on_same_vehicle_can_be_created_but_not_activated(self):
        first = self.make_rental(0, Rental.Status.ACTIVE)
        first.save()
        draft = self.make_rental(10, Rental.Status.DRAFT)
        draft.save()

        draft.status = Rental.Status.ACTIVE
        with self.assertRaises(ValidationError):
            draft.save(update_fields=['status', 'updated_at'])

    def test_can_activate_after_previous_is_completed(self):
        first = self.make_rental(0, Rental.Status.ACTIVE)
        first.save()
        first.status = Rental.Status.COMPLETED
        first.save(update_fields=['status', 'updated_at'])

        second = self.make_rental(10, Rental.Status.ACTIVE)
        second.save()

        self.assertEqual(second.status, Rental.Status.ACTIVE)

    def test_editing_the_active_rental_itself_is_allowed(self):
        first = self.make_rental(0, Rental.Status.ACTIVE)
        first.save()
        first.notes = 'catatan baru'
        first.save()

        first.refresh_from_db()
        self.assertEqual(first.notes, 'catatan baru')


class RentalChangeFormLayoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='form_admin', email='form@example.com', password='password123',
        )
        self.client.force_login(self.user)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_add_form_uses_two_column_layout_with_summary(self):
        response = self.client.get(reverse('admin:rentals_rental_add'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'rental-form-layout')
        self.assertContains(response, 'rental-form-side')
        self.assertContains(response, 'Pelanggan &amp; kendaraan')
        self.assertContains(response, 'Jadwal &amp; odometer')
        self.assertContains(response, 'Tarif &amp; biaya')
        self.assertContains(response, 'Ringkasan')
        for field in ('subtotal_rupiah', 'total_amount_rupiah', 'remaining_amount_rupiah', 'duration_display'):
            self.assertContains(response, f'field-{field}')

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_summary_is_rendered_only_once_and_submit_row_in_side(self):
        response = self.client.get(reverse('admin:rentals_rental_add'))
        html = response.content.decode()

        self.assertEqual(html.count('class="submit-row"'), 1)
        side_start = html.index('class="rental-form-side"')
        self.assertLess(side_start, html.index('class="submit-row"'))
        self.assertEqual(html.count('form-row field-total_amount_rupiah'), 1)
        self.assertEqual(html.count('name="_save"'), 1)


class TwoColumnFormsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='forms_admin', email='forms@example.com', password='password123',
        )
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(
            full_name='Nurhayati', identity_number='ID-FRM',
            phone_number='08120000003', address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category, plate_number='B1FRM', brand='Toyota', model='Avanza',
            year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=1,
        )

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_payment_maintenance_expense_add_forms_use_two_columns(self):
        for name in (
            'admin:rentals_payment_add',
            'admin:rentals_vehiclemaintenance_add',
            'admin:rentals_otherexpense_add',
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
            self.assertContains(response, 'rental-form-layout', msg_prefix=name)
            self.assertEqual(response.content.decode().count('class="submit-row"'), 1, name)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_payment_form_has_order_summary_card_and_readonly_invoice(self):
        response = self.client.get(reverse('admin:rentals_payment_add'))

        self.assertContains(response, 'id="payment-order-summary"')
        self.assertContains(response, 'rental_payment_order_summary'.replace('rental_payment_order_summary', '/payment-summary/'))
        self.assertNotContains(response, 'name="invoice_number"')

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_payment_summary_endpoint_returns_totals(self):
        start = timezone.now() - timedelta(days=3)
        rental = Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=start + timedelta(days=2), start_odometer=1,
            daily_rate=Decimal('100000'), status=Rental.Status.ACTIVE,
        )
        Payment.objects.create(rental=rental, method=Payment.Method.CASH, amount=Decimal('50000'))

        response = self.client.get(reverse('admin:rental_payment_order_summary', args=[rental.pk]))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['total'], 200000)
        self.assertEqual(data['paid'], 50000)
        self.assertEqual(data['remaining'], 150000)
        self.assertEqual(data['status'], 'active')

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_payment_summary_endpoint_requires_permission(self):
        staff = get_user_model().objects.create_user(
            username='nopay', password='password123', is_staff=True,
        )
        self.client.force_login(staff)

        response = self.client.get(reverse('admin:rental_payment_order_summary', args=[1]))

        self.assertEqual(response.status_code, 403)


class BookingCalendarUxTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='cal_admin', email='cal@example.com', password='password123',
        )
        self.client.force_login(self.user)
        customer = Customer.objects.create(
            full_name='Nurhayati', identity_number='ID-CAL',
            phone_number='08120000004', address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category, plate_number='B1CAL', brand='Toyota', model='Avanza',
            year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=1,
        )
        start = timezone.datetime(2026, 8, 2, 9, 0, tzinfo=timezone.get_current_timezone())
        self.rental = Rental.objects.create(
            customer=customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=start + timedelta(days=2), start_odometer=1,
            daily_rate=Decimal('100000'), status=Rental.Status.ACTIVE,
        )
        Payment.objects.create(rental=self.rental, method=Payment.Method.CASH, amount=Decimal('50000'))

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_events_carry_css_classes_and_detail(self):
        response = self.client.get(
            reverse('admin:rental_booking_calendar_events'),
            {'start': '2026-08-01', 'end': '2026-09-01', 'status': 'rented'},
        )
        event = next(e for e in response.json() if e['id'] == f'rental-{self.rental.pk}')

        self.assertIn('bk-event--active', event['classNames'])
        self.assertNotIn('backgroundColor', event)
        detail = event['extendedProps']['detail']
        self.assertEqual(detail['title'], self.rental.invoice_number)
        self.assertEqual(detail['badge']['status'], 'active')
        rows = dict(detail['rows'])
        self.assertEqual(rows['Pelanggan'], 'Nurhayati')
        self.assertEqual(rows['Total'], 'Rp200.000')
        self.assertEqual(rows['Sisa pembayaran'], 'Rp150.000')
        self.assertTrue(any(a['label'] == 'Tambah pembayaran' for a in detail['actions']))

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_page_has_status_chips_and_detail_panel(self):
        response = self.client.get(reverse('admin:rental_booking_calendar'))

        self.assertContains(response, 'id="booking-status-chips"')
        self.assertContains(response, 'id="booking-detail"')
        self.assertContains(response, 'Booking baru')
        self.assertContains(response, 'data-status="maintenance"')


class DashboardRedesignTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='dash_admin', email='dash@example.com', password='password123',
        )
        self.customer = Customer.objects.create(
            full_name='Nurhayati', identity_number='ID-DSH',
            phone_number='08120000005', address='Bandung',
        )
        category = VehicleCategory.objects.create(name='MPV')
        self.vehicle = Vehicle.objects.create(
            category=category, plate_number='B1DSH', brand='Toyota', model='Avanza',
            year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=1,
        )

    def at(self, month, day):
        return timezone.datetime(2026, month, day, 9, 0, tzinfo=timezone.get_current_timezone())

    def rental(self, start, end, status):
        return Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=end, start_odometer=1, daily_rate=Decimal('100000'), status=status,
        )

    def test_series_compare_and_net_profit(self):
        rental = self.rental(self.at(3, 1), self.at(3, 3), Rental.Status.COMPLETED)
        for month, amount in ((3, '200000'), (4, '300000')):
            Payment.objects.create(
                rental=rental, method=Payment.Method.CASH, amount=Decimal(amount),
                payment_date=self.at(month, 10),
            )
        OtherExpense.objects.create(
            expense_type=ExpenseType.objects.get(name='Pajak kendaraan'),
            expense_date=self.at(4, 5), description='Pajak', total_cost=Decimal('50000'),
        )

        context = get_dashboard_context(RequestFactory().get('/admin/', {'period': '2026-04'}))

        rows = context['chart']['rows']
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[-1]['income_text'], 'Rp300.000')
        self.assertEqual(rows[-2]['income_text'], 'Rp200.000')
        self.assertEqual(rows[-1]['income_height'], 100)
        self.assertEqual(context['net_profit_full'], 'Rp250.000')
        self.assertEqual(context['income_change']['tone'], 'good')
        self.assertIn('Naik 50%', context['income_change']['text'])

    def test_utilization_counts_confirmed_days_once(self):
        # April 2026: 30 hari, 1 kendaraan; order 1-3 April = 3 hari tersewa.
        self.rental(self.at(4, 1), self.at(4, 3), Rental.Status.COMPLETED)
        self.rental(self.at(4, 10), self.at(4, 20), Rental.Status.DRAFT)

        context = get_dashboard_context(RequestFactory().get('/admin/', {'period': '2026-04'}))

        self.assertEqual(context['fleet']['utilization'], 10)

    def test_agenda_and_attention_actions(self):
        now = timezone.now()
        active = self.rental(now - timedelta(days=5), now + timedelta(days=2), Rental.Status.ACTIVE)

        context = get_dashboard_context(RequestFactory().get('/admin/'))

        self.assertTrue(any(
            item['kind'] == 'Kembali' and 'Nurhayati' in item['text'] for item in context['agenda']
        ))
        unpaid = context['attention']['unpaid'][0]
        self.assertEqual(unpaid['action_label'], 'Catat bayar')
        self.assertTrue(unpaid['action_url'].endswith(f'?rental={active.pk}'))
        self.assertEqual(context['outstanding_count'], 1)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_dashboard_page_has_new_sections(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:index'))

        for text in ('Laba bersih', 'Armada', 'Agenda 7 hari ke depan', 'Perlu perhatian',
                     'Aktivitas terbaru', '+ Order rental'):
            self.assertContains(response, text)
        # Navigasi memakai sidebar yang sama dengan halaman lain.
        self.assertContains(response, 'id="nav-sidebar"')
        self.assertNotContains(response, 'dash-menu')


class SidebarDashboardMenuTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser(
            username='nav_admin', email='nav@example.com', password='password123',
        )
        self.client.force_login(self.user)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_sidebar_has_dashboard_link_and_no_favorites(self):
        response = self.client.get(reverse('admin:index'))
        html = response.content.decode()

        self.assertIn('rental-nav-home current', html)
        self.assertIn('data-menu-title="Dashboard"', html)
        self.assertNotIn('rental-nav-favorite', html)
        self.assertNotIn('Menu favorit', html)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_dashboard_link_not_current_on_other_pages(self):
        response = self.client.get(reverse('admin:rentals_rental_changelist'))

        self.assertContains(response, 'data-menu-title="Dashboard"')
        self.assertNotContains(response, 'rental-nav-home current')


@override_settings(SECURE_SSL_REDIRECT=False)
class AddFormPageTests(TestCase):
    PAGES = {
        'customer': 'pelanggan',
        'vehiclecategory': 'kategori kendaraan',
        'vehicle': 'kendaraan',
        'maintenancecategory': 'kategori maintenance',
        'maintenancevendor': 'bengkel',
        'expensetype': 'jenis biaya',
        'rental': 'order rental',
        'payment': 'pembayaran',
        'vehiclemaintenance': 'maintenance kendaraan',
        'otherexpense': 'biaya lain',
    }

    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('formadmin', 'f@example.com', 'x'))

    def test_add_pages_use_two_column_layout_with_cancel_link(self):
        for model, noun in self.PAGES.items():
            with self.subTest(model=model):
                response = self.client.get(reverse(f'admin:rentals_{model}_add'))
                self.assertContains(response, f'Tambah {noun}')
                self.assertContains(response, 'rental-form-layout--add')
                self.assertContains(response, 'rental-cancel-link')

    def test_new_vehicle_offers_save_and_upload_photo(self):
        response = self.client.get(reverse('admin:rentals_vehicle_add'))
        self.assertContains(response, 'Simpan &amp; unggah foto')
        # Formset foto tetap dikirim walau disembunyikan.
        self.assertContains(response, 'photos-TOTAL_FORMS')

    def test_vendor_can_be_saved_from_new_layout(self):
        response = self.client.post(reverse('admin:rentals_maintenancevendor_add'), {'name': 'Bengkel Uji', '_save': '1'})
        self.assertRedirects(response, reverse('admin:rentals_maintenancevendor_changelist'))

    def test_popup_has_no_cancel_link(self):
        response = self.client.get(reverse('admin:rentals_vehiclecategory_add') + '?_popup=1')
        self.assertNotContains(response, 'rental-cancel-link')


@override_settings(SECURE_SSL_REDIRECT=False)
class AuthPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser('authadmin', 'a@example.com', 'sandi-uji-123')

    def test_login_page_shows_new_card_and_short_error(self):
        response = self.client.get(reverse('admin:login'))
        self.assertContains(response, 'Masuk ke Zandev POS')
        response = self.client.post(reverse('admin:login'), {'username': 'authadmin', 'password': 'salah'})
        self.assertContains(response, 'Nama pengguna atau sandi salah.')
        self.assertContains(response, 'auth-card has-error')

    def test_logout_page_and_post_only_logout(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse('admin:index'))
        # Auto-logout mengirim form ini; GET ke URL logout ditolak Django.
        self.assertContains(page, 'data-logout-form')
        self.assertNotContains(page, "window.location.href = '/admin/logout/'")
        self.assertEqual(self.client.get(reverse('admin:logout')).status_code, 405)
        response = self.client.post(reverse('admin:logout'))
        self.assertContains(response, 'Anda sudah keluar')
        self.assertContains(response, 'Masuk kembali')
        self.assertNotContains(response, 'var timeoutSec')


@override_settings(SECURE_SSL_REDIRECT=False, DASHBOARD_CACHE_SECONDS=0)
class SevereBugRegressionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_superuser('bugadmin', 'b@example.com', 'sandi-uji-123')
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(
            full_name='Uji Bug', identity_number='ID-BUG', phone_number='0812', address='Bandung',
        )
        self.category = VehicleCategory.objects.create(name='MPV Bug')
        self.vehicle = self.make_vehicle('B1BUG')

    def make_vehicle(self, plate):
        return Vehicle.objects.create(
            category=self.category, plate_number=plate, brand='Toyota', model='Avanza', year=2024,
            transmission=Vehicle.Transmission.MANUAL, fuel_type=Vehicle.FuelType.GASOLINE,
            daily_rate=Decimal('100000'), odometer=10,
        )

    def make_rental(self, **kwargs):
        start = timezone.make_aware(datetime(2030, 3, 1, 9))
        return Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=start,
            expected_return_at=start + timedelta(days=2), start_odometer=10,
            daily_rate=Decimal('100000'), **kwargs,
        )

    def set_status(self, rental, status):
        rental.status = status
        rental.save(update_fields=['status', 'updated_at'])

    def reschedule(self, rental):
        return self.client.post(
            reverse('admin:rental_booking_calendar_reschedule'),
            data=json.dumps({'event_id': f'rental-{rental.pk}', 'start': '2030-03-10'}),
            content_type='application/json',
        )

    def test_successful_logins_with_next_are_not_rate_limited(self):
        data = {'username': 'bugadmin', 'password': 'sandi-uji-123', 'next': '/admin/rentals/rental/'}
        for _ in range(7):
            self.client.logout()
            response = self.client.post(reverse('admin:login'), data)
            self.assertEqual(response.status_code, 302)

    def test_staff_without_permission_cannot_use_custom_views(self):
        rental = self.make_rental()
        photo = VehiclePhoto.objects.create(vehicle=self.vehicle, url='https://example.com/a.jpg')
        self.client.force_login(get_user_model().objects.create_user(
            'noperm', password='sandi-uji-123', is_staff=True,
        ))

        self.assertEqual(self.reschedule(rental).status_code, 403)
        for name in ('rental_booking_calendar', 'rental_booking_calendar_events',
                     'rental_financial_report', 'rental_financial_report_export'):
            self.assertEqual(self.client.get(reverse(f'admin:{name}')).status_code, 403, name)
        for name in ('vehicle_photo_delete', 'vehicle_photo_update_order'):
            url = reverse(f'admin:{name}', args=[self.vehicle.pk, photo.pk])
            self.assertEqual(self.client.post(url, {'order': 2}).status_code, 403, name)
        url = reverse('admin:vehicle_photo_upload', args=[self.vehicle.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(VehiclePhoto.objects.filter(pk=photo.pk).exists())

    def test_completed_rental_cannot_be_rescheduled(self):
        rental = self.make_rental()
        self.set_status(rental, Rental.Status.ACTIVE)
        self.set_status(rental, Rental.Status.COMPLETED)
        self.assertEqual(self.reschedule(rental).status_code, 400)

    def test_reschedule_moves_return_time_with_the_booking(self):
        rental = self.make_rental()
        rental.returned_at = rental.expected_return_at
        rental.save()
        total = rental.total_amount

        self.assertEqual(self.reschedule(rental).status_code, 200)

        rental.refresh_from_db()
        self.assertEqual(rental.returned_at, rental.expected_return_at)
        self.assertEqual(rental.total_amount, total)

    def test_fee_added_later_follows_rental_status(self):
        rental = self.make_rental()
        self.set_status(rental, Rental.Status.ACTIVE)
        rental.additional_fee = Decimal('50000')
        rental.save()
        self.assertEqual(rental.other_expenses.get().status, OtherExpense.Status.IN_PROGRESS)

        self.set_status(rental, Rental.Status.COMPLETED)
        self.assertEqual(rental.other_expenses.get().status, OtherExpense.Status.COMPLETED)

    def test_swapping_vehicle_on_active_rental_moves_rented_status(self):
        other = self.make_vehicle('B2BUG')
        rental = self.make_rental()
        self.set_status(rental, Rental.Status.ACTIVE)

        rental.vehicle = other
        rental.save()

        self.vehicle.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.AVAILABLE)
        self.assertEqual(other.status, Vehicle.Status.RENTED)

    def test_unpaid_completed_rental_stays_in_outstanding(self):
        rental = self.make_rental()
        self.set_status(rental, Rental.Status.ACTIVE)
        self.set_status(rental, Rental.Status.COMPLETED)

        attention = get_attention_items()

        self.assertEqual(attention['unpaid_count'], 1)
        self.assertEqual(attention['outstanding_total'], Decimal('200000'))
        url = reverse('admin:rentals_rental_changelist') + '?status__in=active,completed'
        self.assertContains(self.client.get(url), rental.invoice_number)


class UnpaidCompletedQueryTests(TestCase):
    """Saringan di database harus sejalan dengan `Rental.remaining_amount`."""

    def test_database_filter_matches_billing_rules(self):
        customer = Customer.objects.create(
            full_name='Uji Saring', identity_number='ID-SARING', phone_number='0812', address='Bandung',
        )
        vehicle = Vehicle.objects.create(
            category=VehicleCategory.objects.create(name='MPV Saring'), plate_number='B1SRG',
            brand='Toyota', model='Avanza', year=2024, transmission=Vehicle.Transmission.MANUAL,
            fuel_type=Vehicle.FuelType.GASOLINE, daily_rate=Decimal('100000'), odometer=10,
        )
        start = timezone.make_aware(datetime(2030, 3, 1, 9))
        day = timedelta(days=1)

        # (nama, rencana kembali, waktu kembali, biaya tambahan, diskon, dibayar, masih berutang)
        cases = [
            ('belum-bayar', 2 * day, None, 0, 0, [], True),
            ('lunas-dicicil', 2 * day, None, 0, 0, ['50000', '150000'], False),
            ('lebih-bayar', day, None, 0, 0, ['150000'], False),
            ('lewat-semenit', day + timedelta(minutes=1), None, 0, 0, ['100000'], True),
            ('telat-kembali', day, 3 * day, 0, 0, ['100000'], True),
            ('kembali-cepat', 3 * day, day, 0, 0, ['100000'], False),
            ('biaya-tambahan', day, None, 25000, 0, ['100000'], True),
            ('diskon', day, None, 0, 25000, ['75000'], False),
            ('selisih-pecahan', day, None, 0, 0, ['99999.80'], False),
        ]
        expected = set()
        for name, due, returned, fee, discount, payments, owes in cases:
            rental = Rental.objects.bulk_create([Rental(
                customer=customer, vehicle=vehicle, invoice_number=name, status=Rental.Status.COMPLETED,
                start_at=start, expected_return_at=start + due,
                returned_at=start + returned if returned else None, start_odometer=10,
                daily_rate=Decimal('100000'), additional_fee=fee, discount_amount=discount,
            )])[0]
            Payment.objects.bulk_create([
                Payment(rental=rental, method='cash', amount=Decimal(amount), invoice_number=f'{name}-{index}')
                for index, amount in enumerate(payments)
            ])
            self.assertEqual(rental.remaining_amount > 0, owes, name)
            if owes:
                expected.add(name)

        fetched = {r.invoice_number for r in get_unpaid_completed_rentals()}
        # Selisih pecahan boleh lolos saringan; dibuang lagi oleh remaining_amount.
        self.assertEqual(fetched - {'selisih-pecahan'}, expected)
        self.assertEqual(get_attention_items()['unpaid_count'], len(expected))


@override_settings(SECURE_SSL_REDIRECT=False, DASHBOARD_CACHE_SECONDS=0)
class MediumBugRegressionTests(TestCase):
    setUp = SevereBugRegressionTests.setUp
    make_vehicle = SevereBugRegressionTests.make_vehicle
    make_rental = SevereBugRegressionTests.make_rental
    set_status = SevereBugRegressionTests.set_status

    def at(self, day, hour=9):
        return timezone.make_aware(datetime(2030, 3, day, hour))

    def complete_early(self):
        rental = self.make_rental()
        rental.expected_return_at = self.at(20)
        rental.save()
        self.set_status(rental, Rental.Status.ACTIVE)
        rental.returned_at = self.at(2)
        rental.save()
        self.set_status(rental, Rental.Status.COMPLETED)
        return rental

    def events(self, **params):
        return self.client.get(reverse('admin:rental_booking_calendar_events'), params).json()

    def test_dashboard_expense_skips_planned_like_report(self):
        self.make_rental(additional_fee=Decimal('50000'))
        self.assertEqual(get_money_series(2030, 3)[-1]['expense'], 0)

    def test_report_csv_uses_local_date(self):
        Payment.objects.create(
            rental=self.make_rental(), method='cash', amount=1, payment_date=self.at(1, 2),
        )
        body = self.client.get(
            reverse('admin:rental_financial_report_export'),
            {'start_date': '2030-03-01', 'end_date': '2030-03-31'},
        ).content.decode()
        self.assertIn('Pembayaran,2030-03-01,', body)

    def test_rented_vehicle_is_free_on_unbooked_dates(self):
        self.set_status(self.make_rental(), Rental.Status.ACTIVE)
        events = self.events(start='2030-05-01', end='2030-06-01', status='available')
        self.assertEqual(len(events), 1)

    def test_overdue_vehicle_is_not_free_today(self):
        now = timezone.now()
        rental = Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=now - timedelta(days=5),
            expected_return_at=now - timedelta(days=3), start_odometer=10,
            daily_rate=Decimal('100000'),
        )
        self.set_status(rental, Rental.Status.ACTIVE)
        today = timezone.localdate()
        events = self.events(
            start=today.isoformat(), end=(today + timedelta(days=3)).isoformat(), status='available',
        )
        self.assertEqual([e['start'] for e in events], [(today + timedelta(days=1)).isoformat()])

    def test_early_return_frees_the_slot_and_stays_editable(self):
        first = self.complete_early()
        second = Rental.objects.create(
            customer=self.customer, vehicle=self.vehicle, start_at=self.at(5),
            expected_return_at=self.at(7), start_odometer=10, daily_rate=Decimal('100000'),
        )
        self.set_status(second, Rental.Status.ACTIVE)
        first.notes = 'diubah setelah unit dibooking lagi'
        first.full_clean()

    def test_unusable_vehicle_cannot_be_activated(self):
        rental = self.make_rental()
        self.vehicle.status = Vehicle.Status.INACTIVE
        self.vehicle.save()
        with self.assertRaises(ValidationError):
            self.set_status(Rental.objects.get(pk=rental.pk), Rental.Status.ACTIVE)

    def test_completion_keeps_maintenance_status(self):
        rental = self.make_rental()
        self.set_status(rental, Rental.Status.ACTIVE)
        Vehicle.objects.filter(pk=self.vehicle.pk).update(status=Vehicle.Status.MAINTENANCE)
        rental = Rental.objects.get(pk=rental.pk)
        rental.notes = 'tetap bisa diedit'
        rental.save()
        self.set_status(rental, Rental.Status.COMPLETED)
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.MAINTENANCE)

    def test_invalid_discount_and_return_time_are_rejected(self):
        rental = self.make_rental()
        rental.discount_amount = Decimal('999999')
        rental.returned_at = self.at(1) - timedelta(days=1)
        with self.assertRaises(ValidationError) as error:
            rental.full_clean()
        self.assertEqual(
            set(error.exception.message_dict), {'discount_amount', 'returned_at'},
        )

    def test_deleting_draft_removes_its_planned_expense(self):
        self.make_rental(additional_fee=Decimal('50000')).delete()
        self.assertFalse(OtherExpense.objects.exists())

    def test_non_numeric_photo_order_is_a_bad_request(self):
        photo = VehiclePhoto.objects.create(vehicle=self.vehicle, url='https://example.com/a.jpg')
        url = reverse('admin:vehicle_photo_update_order', args=[self.vehicle.pk, photo.pk])
        self.assertEqual(self.client.post(url, {'order': 'abc'}).status_code, 400)
