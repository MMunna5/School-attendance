from unittest.mock import patch
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth.models import User
from django.utils import timezone
from datetime import timedelta
import requests

from .models import AbsenceSms, TeacherAbsenceSms, Teacher, Student, Attendance, TeacherAttendance, EmergencySmsCampaign, EmergencySmsRecipient
from .management.commands.process_sms_queue import Command as SmsQueueCommand
from .sms_utils import send_sms, send_bulk_sms, append_school_name, build_absent_message, normalize_sms_number
from .views import send_absent_sms


class HealthCheckTests(TestCase):
    def test_health_check_endpoint(self):
        client = Client()
        response = client.get(reverse('health_check'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class AuthenticationAndSecurityTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.password = "Secr3tPass!123"
        self.admin_user = User.objects.create_superuser(
            username="admin_test",
            password=self.password,
            email="admin@example.com",
        )
        self.teacher_user = User.objects.create_user(
            username="teacher_test",
            password=self.password,
        )
        self.teacher = Teacher.objects.create(
            user=self.teacher_user,
            name="Test Teacher",
            mobile="01700000000",
            assigned_classes="Ten",
            employment_type=Teacher.EMPLOYMENT_FULL,
        )

    def test_login_page_loads(self):
        response = self.client.get(reverse('login'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance Register")

    def test_dashboard_redirects_unauthenticated(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_teacher_dashboard_authenticated(self):
        self.client.login(username="teacher_test", password=self.password)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Teacher")

    def test_admin_dashboard_authenticated(self):
        self.client.login(username="admin_test", password=self.password)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Admin")


class ModelAndAttendanceTests(TestCase):
    def setUp(self):
        self.student = Student.objects.create(
            roll_no="01",
            name="Rahim Uddin",
            class_name="Ten",
            section="A",
            parent_mobile="01800000000",
        )
        self.teacher_user = User.objects.create_user(
            username="t_rahim",
            password="password123",
        )
        self.teacher = Teacher.objects.create(
            user=self.teacher_user,
            name="Master Rahim",
            mobile="01900000000",
            assigned_classes="Ten",
            employment_type=Teacher.EMPLOYMENT_FULL,
        )

    def test_student_str_and_ordering(self):
        self.assertEqual(str(self.student), "01 - Rahim Uddin (Class TenA)")

    def test_teacher_str_and_classes(self):
        self.assertEqual(self.teacher.get_class_list(), ["Ten"])
        self.assertIn("Master Rahim (Ten)", str(self.teacher))

    def test_attendance_creation(self):
        today = timezone.now().date()
        att = Attendance.objects.create(
            student=self.student,
            date=today,
            is_present=True,
        )
        self.assertEqual(att.student, self.student)
        self.assertTrue(att.is_present)

    def test_teacher_attendance_creation(self):
        today = timezone.now().date()
        t_att = TeacherAttendance.objects.create(
            teacher=self.teacher,
            date=today,
            is_present=True,
        )
        self.assertEqual(t_att.teacher, self.teacher)
        self.assertTrue(t_att.is_present)

    def test_class_is_locked_after_partial_attendance(self):
        Attendance.objects.create(
            student=self.student,
            date=timezone.now().date(),
            is_present=True,
        )
        new_student = Student.objects.create(
            roll_no="02",
            name="Amina Rahman",
            class_name="Ten",
            section="A",
            parent_mobile="01800000001",
        )
        client = Client()
        client.login(username="t_rahim", password="password123")

        response = client.get(reverse('attendance_page'))
        self.assertTrue(response.context['already_marked'])
        self.assertContains(response, "Attendance for this class has already been taken today.")
        self.assertFalse(Attendance.objects.filter(student=new_student, date=timezone.now().date()).exists())

    def test_same_day_resubmission_queues_sms_only_once(self):
        client = Client()
        client.login(username="t_rahim", password="password123")
        post_data = {f'att_{self.student.id}': 'absent'}

        first_response = client.post(reverse('attendance_page'), post_data)
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(AbsenceSms.objects.filter(student=self.student).count(), 1)
        self.assertEqual(AbsenceSms.objects.get(student=self.student).status, AbsenceSms.STATUS_PENDING)

        second_response = client.post(reverse('attendance_page'), post_data)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(AbsenceSms.objects.filter(student=self.student).count(), 1)

    @patch('attendance.views.time.sleep')
    @patch('attendance.views.send_sms')
    def test_absent_sms_sends_to_every_recipient(self, mock_send_sms, mock_sleep):
        mock_send_sms.return_value = (True, "Ok: SMS Sent Successfully")
        students = [
            Student.objects.create(
                roll_no=str(index),
                name=f"Student {index}",
                class_name="Ten",
                section="A",
                parent_mobile=f"0180000000{index}",
            )
            for index in range(2, 5)
        ]

        sent_count, failed = send_absent_sms(
            students,
            build_absent_message,
            "06-Sep-26",
            lambda student: student.parent_mobile,
        )

        self.assertEqual(sent_count, 3)
        self.assertEqual(failed, [])
        self.assertEqual(mock_send_sms.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    def test_previous_day_status_does_not_change_next_day_default_present(self):
        Attendance.objects.create(
            student=self.student,
            date=timezone.now().date() - timedelta(days=1),
            is_present=False,
        )
        client = Client()
        client.login(username="t_rahim", password="password123")

        response = client.get(reverse('attendance_page'))
        self.assertFalse(response.context['already_marked'])
        self.assertEqual(response.context['student_rows'][0]['present_checked'], 'checked')
        self.assertEqual(response.context['student_rows'][0]['absent_checked'], '')

    def test_attendance_page_shows_present_absent_and_unrecorded_history(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        two_days_ago = today - timedelta(days=2)
        Attendance.objects.create(
            student=self.student,
            date=yesterday,
            is_present=True,
        )
        Attendance.objects.create(
            student=self.student,
            date=two_days_ago,
            is_present=False,
        )
        # These records make three additional class-wide active days.
        another_student = Student.objects.create(
            roll_no="02",
            name="Amina Rahman",
            class_name="Ten",
            section="A",
            parent_mobile="01800000001",
        )
        for offset in (3, 4, 5):
            Attendance.objects.create(
                student=another_student,
                date=today - timedelta(days=offset),
                is_present=True,
            )

        client = Client()
        client.login(username="t_rahim", password="password123")
        response = client.get(reverse('attendance_page'))

        self.assertEqual(response.status_code, 200)
        history = {
            item['date']: item['status']
            for item in response.context['student_rows'][0]['history']
        }
        self.assertEqual(len(history), 5)
        self.assertEqual(history[yesterday], 'present')
        self.assertEqual(history[two_days_ago], 'absent')
        self.assertEqual(history[today - timedelta(days=3)], 'none')
        self.assertEqual(history[today - timedelta(days=5)], 'none')
        self.assertContains(response, 'attendance-week-days')
        self.assertContains(response, 'attendance-day-present')
        self.assertContains(response, 'attendance-day-absent')
        self.assertContains(response, 'attendance-day-none')
        self.assertContains(response, 'Last five active attendance days')
        self.assertContains(response, 'attendance-day-date')
        self.assertContains(response, 'flex-wrap:nowrap')

    def test_new_attendance_defaults_every_student_to_present(self):
        client = Client()
        client.login(username="t_rahim", password="password123")

        response = client.get(reverse('attendance_page'))

        self.assertEqual(response.context['student_rows'][0]['present_checked'], 'checked')
        self.assertEqual(response.context['student_rows'][0]['absent_checked'], '')
        self.assertContains(response, 'peer-checked:bg-present')
        self.assertContains(response, 'peer-checked:bg-absent')

    def test_attendance_page_shows_class_completion_status(self):
        client = Client()
        client.login(username="t_rahim", password="password123")

        response = client.get(reverse('attendance_page'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['class_statuses'][0]['name'], 'Ten')
        self.assertFalse(response.context['class_statuses'][0]['is_complete'])
        self.assertNotContains(response, '{{ status.student_count }}')

    @patch('attendance.management.commands.process_sms_queue.send_sms')
    def test_sms_worker_marks_queued_message_sent(self, mock_send_sms):
        mock_send_sms.return_value = (True, "Ok: SMS Sent Successfully")
        message = AbsenceSms.objects.create(
            student=self.student,
            date=timezone.now().date(),
        )

        SmsQueueCommand().deliver(message)

        message.refresh_from_db()
        self.assertEqual(message.status, AbsenceSms.STATUS_SENT)
        self.assertIsNotNone(message.sent_at)
        mock_send_sms.assert_called_once()

    @patch('attendance.management.commands.process_sms_queue.send_sms')
    def test_sms_worker_marks_teacher_message_sent(self, mock_send_sms):
        mock_send_sms.return_value = (True, "Ok: SMS Sent Successfully")
        message = TeacherAbsenceSms.objects.create(
            teacher=self.teacher,
            date=timezone.now().date(),
        )

        command = SmsQueueCommand()
        command.deliver_teacher(message)

        message.refresh_from_db()
        self.assertEqual(message.status, TeacherAbsenceSms.STATUS_SENT)
        self.assertIsNotNone(message.sent_at)
        mock_send_sms.assert_called_once()

    def test_emergency_batch_marks_duplicate_numbers_before_sending(self):
        campaign = EmergencySmsCampaign.objects.create(
            message="School is closed today.",
            target_type="all",
            total_recipients=2,
        )
        EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000", recipient_type="guardian",
        )
        duplicate = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="+8801700000000", recipient_type="guardian",
        )

        claimed = SmsQueueCommand().claim_next_emergency_batch()

        self.assertEqual(len(claimed), 1)
        duplicate.refresh_from_db()
        self.assertEqual(duplicate.status, EmergencySmsRecipient.STATUS_DUPLICATE)

    @patch('attendance.management.commands.process_sms_queue.send_bulk_sms')
    def test_emergency_batch_updates_each_recipient_from_provider_response(self, mock_bulk):
        campaign = EmergencySmsCampaign.objects.create(
            message="School is closed today.",
            target_type="all",
            total_recipients=2,
        )
        first = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000", recipient_type="guardian",
        )
        second = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01800000000", recipient_type="guardian",
        )
        mock_bulk.return_value = {
            "+8801700000000": {"status": "SENT", "statusmsg": "accepted"},
            "+8801800000000": {"status": "FAILED", "statusmsg": "invalid"},
        }

        command = SmsQueueCommand()
        claimed = command.claim_next_emergency_batch()
        self.assertEqual(len(claimed), 2)
        command.deliver_emergency_batch(claimed)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, EmergencySmsRecipient.STATUS_SENT)
        self.assertEqual(second.status, EmergencySmsRecipient.STATUS_FAILED)
        mock_bulk.assert_called_once()

    def test_teacher_attendance_queues_absence_sms(self):
        admin = User.objects.create_superuser(
            username='teacher_attendance_admin',
            password='password123',
        )
        client = Client()
        client.force_login(admin)

        response = client.post(
            reverse('mark_teacher_attendance'),
            {
                'section': 'full',
                f'att_{self.teacher.id}': 'absent',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(TeacherAbsenceSms.objects.filter(teacher=self.teacher).count(), 1)
        self.assertContains(response, 'absence SMS queued for background delivery')


class ExportAndReportTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            username="admin_export",
            password="password123",
        )
        self.client.login(username="admin_export", password="password123")
        self.student = Student.objects.create(
            roll_no="05",
            name="Karim Khan",
            class_name="Nine",
            section="B",
        )

    def test_export_attendance_excel(self):
        today_str = timezone.now().date().isoformat()
        response = self.client.get(reverse('export_attendance'), {'class': 'Nine', 'date': today_str})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("attachment; filename=", response['Content-Disposition'])

    def test_class_attendance_reports_ignore_invalid_date(self):
        response = self.client.get(
            reverse('attendance_history'),
            {'class': '8', 'date': 'not-a-date'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['date_filter'], timezone.now().date().isoformat())

        response = self.client.get(
            reverse('export_attendance'),
            {'class': '8', 'date': 'not-a-date'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_attendance_history_can_show_all_classes(self):
        response = self.client.get(
            reverse('attendance_history'),
            {'class': '__all__'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['all_classes_selected'])
        self.assertEqual(len(response.context['records']), 1)
        self.assertContains(response, "All Classes")

        legacy_response = self.client.get(
            reverse('attendance_history'),
            {'class': 'all'},
        )
        self.assertEqual(legacy_response.status_code, 200)
        self.assertTrue(legacy_response.context['all_classes_selected'])

    def test_attendance_history_uses_natural_class_order(self):
        for class_name in ('Testing', '10', '2', '1', 'Play-2', 'Play-1'):
            Student.objects.create(
                roll_no=class_name,
                name=f"Student {class_name}",
                class_name=class_name,
                section='A',
            )

        response = self.client.get(
            reverse('attendance_history'),
            {'class': '__all__'},
        )

        class_names = [item['name'] for item in response.context['all_classes']]
        self.assertEqual(class_names, ['Play-1', 'Play-2', '1', '2', '10', 'Nine', 'Testing'])
        record_class_names = [item['student'].class_name for item in response.context['records']]
        self.assertEqual(record_class_names, class_names)

    def test_export_teacher_attendance_excel(self):
        response = self.client.get(reverse('export_teacher_attendance'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


class SMSUtilityTests(TestCase):
    def test_sms_message_builder(self):
        msg = build_absent_message("Rahim", "01-Jan-26", roll_no="01", class_name="Ten")
        self.assertIn("Rahim", msg)
        self.assertIn("Roll: 01", msg)
        self.assertIn("Class: Ten", msg)
        self.assertIn("ABSENT", msg)

    def test_normalize_sms_number(self):
        self.assertEqual(normalize_sms_number("01700000000"), "+8801700000000")
        self.assertEqual(normalize_sms_number("+8801700000000"), "+8801700000000")

    @patch('attendance.sms_utils.requests.get')
    def test_send_sms_success(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = "Success: SMS queued"

        with self.settings(SMS_TOKEN="test_dummy_token"):
            success, text = send_sms("01700000000", "Test message")
            self.assertTrue(success)
            self.assertIn("Success", text)
            self.assertEqual(mock_get.call_args.kwargs["params"]["to"], "+8801700000000")

    @patch('attendance.sms_utils.requests.get')
    def test_send_sms_json_sent_response(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = '[{"status": "SENT", "statusmsg": "SMS Sent Successfully"}]'

        with self.settings(SMS_TOKEN="test_dummy_token"):
            success, _ = send_sms("01700000000", "Test message")
            self.assertTrue(success)

    @patch('attendance.sms_utils.requests.post')
    def test_send_bulk_sms_maps_each_provider_result_by_number(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.text = '[{"to":"+8801700000000","status":"SENT","statusmsg":"accepted"},{"to":"+8801800000000","status":"FAILED","statusmsg":"invalid"}]'
        mock_post.return_value.json.return_value = [
            {"to": "+8801700000000", "status": "SENT", "statusmsg": "accepted"},
            {"to": "+8801800000000", "status": "FAILED", "statusmsg": "invalid"},
        ]

        with self.settings(SMS_TOKEN="test_dummy_token"):
            results = send_bulk_sms(["01700000000", "01800000000"], "Test campaign")

        self.assertEqual(results["+8801700000000"]["status"], "SENT")
        self.assertEqual(results["+8801800000000"]["status"], "FAILED")
        self.assertEqual(mock_post.call_args.kwargs["data"]["to"], "+8801700000000,+8801800000000")

    @patch('attendance.sms_utils.requests.get')
    def test_send_sms_network_error_does_not_leak_token(self, mock_get):
        # Simulate RequestException containing sensitive token in error
        mock_get.side_effect = requests.RequestException("Connection error with url: /api.php?token=secret123")

        with self.settings(SMS_TOKEN="secret123"):
            success, text = send_sms("01700000000", "Test message")
            self.assertFalse(success)
            # Ensure the sensitive token is NEVER leaked in the returned error message
            self.assertNotIn("secret123", text)
            self.assertIn("network connection error", text.lower())

    def test_send_sms_without_token(self):
        with self.settings(SMS_TOKEN=""):
            success, text = send_sms("01700000000", "Test message")
            self.assertFalse(success)
            self.assertIn("not configured", text)


import io
from openpyxl import Workbook
from django.core.files.uploadedfile import SimpleUploadedFile


class StudentUploadTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            username="admin_uploader",
            password="password123",
        )
        self.client.login(username="admin_uploader", password="password123")

    def test_student_bulk_upload_create_and_update(self):
        # 1. First upload: create two students
        wb = Workbook()
        ws = wb.active
        ws.append(["Roll", "Name", "Class", "Section", "Session", "Phone"])
        ws.append(["1", "Student One", "8", "A", "2026", "01711111111"])
        ws.append(["2", "Student Two", "8", "A", "2026", "01722222222"])

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)

        uploaded = SimpleUploadedFile(
            "students_class_8.xlsx",
            out.read(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        response = self.client.post(
            reverse('student_upload'),
            {'excel_file': [uploaded]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Results")
        self.assertContains(response, "2 added, 0 updated")

        self.assertTrue(Student.objects.filter(class_name="8", section="A", roll_no="1").exists())
        self.assertTrue(Student.objects.filter(class_name="8", section="A", roll_no="2").exists())

        # 2. Second upload: update student 1 name and add student 3
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.append(["Roll", "Name", "Class", "Section", "Session", "Phone"])
        ws2.append(["1", "Student One Updated", "8", "A", "2026", "01711111111"])
        ws2.append(["3", "Student Three", "8", "A", "2026", "01733333333"])

        out2 = io.BytesIO()
        wb2.save(out2)
        out2.seek(0)

        uploaded2 = SimpleUploadedFile(
            "students_class_8_v2.xlsx",
            out2.read(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        response2 = self.client.post(
            reverse('student_upload'),
            {'excel_file': [uploaded2]},
        )
        self.assertEqual(response2.status_code, 200)
        self.assertContains(response2, "1 added, 1 updated")

        s1 = Student.objects.get(class_name="8", section="A", roll_no="1")
        self.assertEqual(s1.name, "Student One Updated")



class SmsQueueReliabilityRegressionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="sms_retry_admin",
            password="password123",
        )
        self.client = Client()
        self.client.force_login(self.admin)
        self.student = Student.objects.create(
            roll_no="991",
            name="Queue Regression Student",
            class_name="QueueRegression",
            section="A",
            parent_mobile="01700000000",
        )
        self.teacher = Teacher.objects.create(
            name="Queue Regression Teacher",
            mobile="01800000000",
            employment_type=Teacher.EMPLOYMENT_FULL,
        )

    def test_manual_student_retry_resets_exhausted_attempts(self):
        message = AbsenceSms.objects.create(
            student=self.student,
            date=timezone.localdate(),
            status=AbsenceSms.STATUS_FAILED,
            attempts=5,
            last_error="Maximum attempts reached",
        )

        response = self.client.post(
            reverse("sms_status"),
            {"action": "retry", "kind": "student", "id": message.pk},
        )

        self.assertEqual(response.status_code, 302)
        message.refresh_from_db()
        self.assertEqual(message.status, AbsenceSms.STATUS_PENDING)
        self.assertEqual(message.attempts, 0)
        self.assertIsNone(message.next_attempt_at)
        self.assertEqual(message.last_error, "")

    def test_manual_teacher_retry_resets_exhausted_attempts(self):
        message = TeacherAbsenceSms.objects.create(
            teacher=self.teacher,
            date=timezone.localdate(),
            status=TeacherAbsenceSms.STATUS_FAILED,
            attempts=5,
            last_error="Maximum attempts reached",
        )

        response = self.client.post(
            reverse("sms_status"),
            {"action": "retry", "kind": "teacher", "id": message.pk},
        )

        self.assertEqual(response.status_code, 302)
        message.refresh_from_db()
        self.assertEqual(message.status, TeacherAbsenceSms.STATUS_PENDING)
        self.assertEqual(message.attempts, 0)
        self.assertIsNone(message.next_attempt_at)
        self.assertEqual(message.last_error, "")

    @patch("attendance.views.AbsenceSms.objects.bulk_create")
    def test_attendance_and_sms_outbox_roll_back_together(self, mock_bulk_create):
        mock_bulk_create.side_effect = RuntimeError("Simulated outbox insert failure")
        with self.assertRaises(RuntimeError):
            self.client.post(
                reverse("attendance_page") + "?class=QueueRegression",
                {f"att_{self.student.pk}": "absent"},
            )

        self.assertFalse(
            Attendance.objects.filter(
                student=self.student,
                date=timezone.localdate(),
            ).exists()
        )
        self.assertFalse(
            AbsenceSms.objects.filter(
                student=self.student,
                date=timezone.localdate(),
            ).exists()
        )


class EmergencySmsQueueTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="bulk_sms_admin", password="password123")
        self.client = Client()
        self.client.force_login(self.admin)
        self.student = Student.objects.create(
            roll_no="201", name="Bulk Test Student", class_name="Eight",
            section="A", parent_mobile="01700000000",
        )

    def test_bulk_sms_request_only_creates_persistent_queue(self):
        with patch("attendance.management.commands.process_sms_queue.send_sms") as send:
            response = self.client.post(reverse("emergency_sms"), {
                "target_type": "all", "message": "School notice",
            })
        self.assertEqual(response.status_code, 302)
        campaign = EmergencySmsCampaign.objects.get()
        recipient = EmergencySmsRecipient.objects.get(campaign=campaign)
        self.assertEqual(recipient.status, EmergencySmsRecipient.STATUS_PENDING)
        self.assertEqual(recipient.phone_number, "01700000000")
        send.assert_not_called()

    @patch("attendance.management.commands.process_sms_queue.send_sms")
    def test_worker_sends_queued_emergency_sms_and_records_delivery(self, mock_send):
        mock_send.return_value = (True, "Ok: SMS Sent Successfully")
        campaign = EmergencySmsCampaign.objects.create(
            message="Notice", target_type="all", total_recipients=1,
        )
        recipient = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000", recipient_type="student",
        )
        command = SmsQueueCommand()
        claimed = command.claim_next_emergency_message()
        self.assertEqual(claimed.pk, recipient.pk)
        command.deliver_emergency(claimed)
        recipient.refresh_from_db()
        self.assertEqual(recipient.status, EmergencySmsRecipient.STATUS_SENT)
        self.assertIsNotNone(recipient.sent_at)

    @patch("attendance.management.commands.process_sms_queue.send_sms")
    def test_network_ambiguous_delivery_is_not_auto_retried(self, mock_send):
        mock_send.return_value = (False, "SMS delivery failed due to a network connection error.")
        campaign = EmergencySmsCampaign.objects.create(
            message="Notice", target_type="all", total_recipients=1,
        )
        recipient = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000", recipient_type="student",
        )
        command = SmsQueueCommand()
        claimed = command.claim_next_emergency_message()
        command.deliver_emergency(claimed)
        recipient.refresh_from_db()
        self.assertEqual(recipient.status, EmergencySmsRecipient.STATUS_UNKNOWN)
        self.assertIsNone(recipient.next_attempt_at)


class EmergencySmsDuplicateProtectionTests(TestCase):
    def test_campaign_queue_skips_duplicate_phone_after_first_success(self):
        campaign = EmergencySmsCampaign.objects.create(
            message="Notice", target_type="all", total_recipients=2,
        )
        sent = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000",
            recipient_type="student", status=EmergencySmsRecipient.STATUS_SENT,
        )
        duplicate = EmergencySmsRecipient.objects.create(
            campaign=campaign, phone_number="01700000000",
            recipient_type="student", status=EmergencySmsRecipient.STATUS_PENDING,
        )

        command = SmsQueueCommand()
        claimed = command.claim_next_emergency_message()

        self.assertIsNone(claimed)
        duplicate.refresh_from_db()
        self.assertEqual(duplicate.status, EmergencySmsRecipient.STATUS_DUPLICATE)
        self.assertIsNone(duplicate.next_attempt_at)
