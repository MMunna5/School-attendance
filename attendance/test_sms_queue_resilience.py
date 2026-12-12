from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from attendance.models import AbsenceSms, TeacherAbsenceSms, Student, Teacher
from attendance.management.commands.process_sms_queue import Command


class SmsQueueResilienceTests(TestCase):
    def setUp(self):
        self.student = Student.objects.create(
            roll_no="991",
            name="Queue Test Student",
            class_name="Queue-Test",
            section="A",
            parent_mobile="01700000000",
        )
        self.teacher = Teacher.objects.create(
            name="Queue Test Teacher",
            mobile="01800000000",
        )
        self.command = Command()

    def test_exhausted_pending_student_sms_is_marked_failed(self):
        message = AbsenceSms.objects.create(
            student=self.student,
            date=timezone.localdate(),
            attempts=self.command.max_attempts,
            next_attempt_at=timezone.now() - timedelta(minutes=1),
        )

        self.command.expire_exhausted_messages()

        message.refresh_from_db()
        self.assertEqual(message.status, AbsenceSms.STATUS_FAILED)
        self.assertIsNone(message.next_attempt_at)
        self.assertTrue(message.last_error)

    def test_exhausted_pending_teacher_sms_is_marked_failed(self):
        message = TeacherAbsenceSms.objects.create(
            teacher=self.teacher,
            date=timezone.localdate(),
            attempts=self.command.max_attempts,
            next_attempt_at=timezone.now() - timedelta(minutes=1),
        )

        self.command.expire_exhausted_messages()

        message.refresh_from_db()
        self.assertEqual(message.status, TeacherAbsenceSms.STATUS_FAILED)
        self.assertIsNone(message.next_attempt_at)
        self.assertTrue(message.last_error)

    def test_student_sms_claim_has_a_lease_and_is_not_claimed_twice(self):
        AbsenceSms.objects.create(
            student=self.student,
            date=timezone.localdate(),
        )

        first_claim = self.command.claim_next_message()
        second_claim = self.command.claim_next_message()

        self.assertIsNotNone(first_claim)
        self.assertEqual(first_claim.attempts, 1)
        self.assertIsNone(second_claim)

    def test_teacher_sms_claim_has_a_lease_and_is_not_claimed_twice(self):
        TeacherAbsenceSms.objects.create(
            teacher=self.teacher,
            date=timezone.localdate(),
        )

        first_claim = self.command.claim_next_teacher_message()
        second_claim = self.command.claim_next_teacher_message()

        self.assertIsNotNone(first_claim)
        self.assertEqual(first_claim.attempts, 1)
        self.assertIsNone(second_claim)
