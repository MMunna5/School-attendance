import logging
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from attendance.models import AbsenceSms, TeacherAbsenceSms, EmergencySmsRecipient, EmergencySmsLog
from attendance.sms_utils import (
    build_absent_message,
    build_teacher_absent_message,
    send_sms,
    send_bulk_sms,
    sms_segment_count,
    normalize_sms_number,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Deliver queued student absence SMS messages in the background.'

    poll_seconds = 5
    retry_minutes = 5
    claim_minutes = 10
    database_retry_seconds = 10
    max_attempts = 5
    emergency_batch_size = 20

    advisory_lock_key = 731945202612

    def handle(self, *args, **options):
        self._worker_lock_connection = None
        self.stdout.write('SMS queue worker started.')
        while True:
            try:
                # The worker is long-lived. Do not keep an idle PostgreSQL
                # connection open between polls; hosted DBs may close it.
                close_old_connections()
                if not self.acquire_worker_lock():
                    time.sleep(self.poll_seconds)
                    continue

                self.expire_exhausted_messages()

                student_message = self.claim_next_message()
                teacher_message = None if student_message else self.claim_next_teacher_message()
                emergency_batch = (
                    [] if student_message or teacher_message
                    else self.claim_next_emergency_batch()
                )

                if student_message is not None:
                    self.deliver(student_message)
                    time.sleep(1)
                elif teacher_message is not None:
                    self.deliver_teacher(teacher_message)
                    time.sleep(1)
                elif emergency_batch:
                    # GreenWeb supports one-to-many requests for identical
                    # campaign messages; batch recipients to avoid one HTTP
                    # round-trip and one artificial delay per recipient.
                    self.deliver_emergency_batch(emergency_batch)
                else:
                    time.sleep(self.poll_seconds)

            except Exception:
                # A transient SSL/network/database failure must not kill the
                # daemon worker permanently. Discard stale connections and
                # retry the queue after a short backoff.
                logger.exception('SMS queue worker iteration failed; reconnecting and retrying.')
                self._worker_lock_connection = None
                try:
                    connections.close_all()
                except Exception:
                    logger.exception('Could not close one or more stale database connections.')
                time.sleep(self.database_retry_seconds)
            finally:
                try:
                    close_old_connections()
                except Exception:
                    logger.exception('Could not clean up database connections after SMS queue iteration.')

    def acquire_worker_lock(self):
        """
        Ensure only one queue consumer sends SMS at a time across Render
        web processes and background workers. PostgreSQL releases this
        session-level lock automatically if the process/connection dies.
        SQLite development/test runs do not need the distributed lock.
        """
        db = connections['default']
        if db.vendor != 'postgresql':
            return True

        db.ensure_connection()
        raw_connection = db.connection

        if self._worker_lock_connection is raw_connection:
            # Verify the session is still alive; otherwise the outer loop
            # closes it and the next iteration acquires a fresh lock.
            with db.cursor() as cursor:
                cursor.execute('SELECT 1')
            return True

        self._worker_lock_connection = None
        with db.cursor() as cursor:
            cursor.execute(
                'SELECT pg_try_advisory_lock(%s)',
                [self.advisory_lock_key],
            )
            acquired = bool(cursor.fetchone()[0])

        if acquired:
            self._worker_lock_connection = raw_connection
            logger.info('SMS queue worker acquired the PostgreSQL singleton lock.')
        return acquired

    def expire_exhausted_messages(self):
        """Move messages stranded by a worker crash at the attempt limit to Failed."""
        now = timezone.now()
        EmergencySmsRecipient.objects.filter(
            status=EmergencySmsRecipient.STATUS_SENDING,
            next_attempt_at__lte=now,
        ).update(
            status=EmergencySmsRecipient.STATUS_UNKNOWN,
            next_attempt_at=None,
            last_error='Worker stopped while delivery was in progress. Check provider delivery report before retrying.',
        )
        ready_or_stale = Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
        AbsenceSms.objects.filter(
            status=AbsenceSms.STATUS_PENDING,
            attempts__gte=self.max_attempts,
        ).filter(ready_or_stale).update(
            status=AbsenceSms.STATUS_FAILED,
            next_attempt_at=None,
            last_error='Maximum delivery attempts reached; worker stopped before recording a final result.',
        )
        TeacherAbsenceSms.objects.filter(
            status=TeacherAbsenceSms.STATUS_PENDING,
            attempts__gte=self.max_attempts,
        ).filter(ready_or_stale).update(
            status=TeacherAbsenceSms.STATUS_FAILED,
            next_attempt_at=None,
            last_error='Maximum delivery attempts reached; worker stopped before recording a final result.',
        )

    def claim_next_message(self):
        now = timezone.now()
        eligible = (
            Q(status=AbsenceSms.STATUS_PENDING, attempts__lt=self.max_attempts)
            | Q(status=AbsenceSms.STATUS_FAILED, attempts__lt=self.max_attempts)
        )
        with transaction.atomic():
            message = (
                AbsenceSms.objects.select_for_update()
                .select_related('student')
                .filter(eligible)
                .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
                .order_by('created_at')
                .first()
            )
            if message is None:
                return None

            message.attempts += 1
            message.next_attempt_at = now + timedelta(minutes=self.claim_minutes)
            message.save(update_fields=['attempts', 'next_attempt_at'])
            return message

    def claim_next_teacher_message(self):
        now = timezone.now()
        eligible = (
            Q(status=TeacherAbsenceSms.STATUS_PENDING, attempts__lt=self.max_attempts)
            | Q(status=TeacherAbsenceSms.STATUS_FAILED, attempts__lt=self.max_attempts)
        )
        with transaction.atomic():
            message = (
                TeacherAbsenceSms.objects.select_for_update()
                .select_related('teacher')
                .filter(eligible)
                .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
                .order_by('created_at')
                .first()
            )
            if message is None:
                return None

            message.attempts += 1
            message.next_attempt_at = now + timedelta(minutes=self.claim_minutes)
            message.save(update_fields=['attempts', 'next_attempt_at'])
            return message

    def deliver(self, message):
        student = message.student
        if not student.parent_mobile:
            self.mark_failed(message, 'No parent phone number.')
            return

        date_str = message.date.strftime('%d-%b-%y')
        sms = build_absent_message(
            student.name,
            date_str,
            roll_no=student.roll_no,
            class_name=student.class_name,
        )
        segments = sms_segment_count(sms)
        AbsenceSms.objects.filter(pk=message.pk).update(sms_segments=segments)
        try:
            success, response = send_sms(student.parent_mobile, sms)
        except Exception as exc:
            success = False
            response = str(exc)

        if success:
            AbsenceSms.objects.filter(pk=message.pk).update(
                status=AbsenceSms.STATUS_SENT,
                next_attempt_at=None,
                last_error='',
                sent_at=timezone.now(),
            )
        else:
            self.mark_failed(message, response or 'SMS provider rejected the request.')

    def mark_failed(self, message, error):
        AbsenceSms.objects.filter(pk=message.pk).update(
            status=AbsenceSms.STATUS_FAILED,
            next_attempt_at=(
                timezone.now() + timedelta(minutes=self.retry_minutes)
                if message.attempts < self.max_attempts
                else None
            ),
            last_error=str(error)[:1000],
        )

    def deliver_teacher(self, message):
        teacher = message.teacher
        if not teacher.mobile:
            self.mark_teacher_failed(message, 'No teacher phone number.')
            return

        sms = build_teacher_absent_message(
            teacher.name,
            message.date.strftime('%d-%b-%y'),
        )
        segments = sms_segment_count(sms)
        TeacherAbsenceSms.objects.filter(pk=message.pk).update(sms_segments=segments)
        try:
            success, response = send_sms(teacher.mobile, sms)
        except Exception as exc:
            success = False
            response = str(exc)

        if success:
            TeacherAbsenceSms.objects.filter(pk=message.pk).update(
                status=TeacherAbsenceSms.STATUS_SENT,
                next_attempt_at=None,
                last_error='',
                sent_at=timezone.now(),
            )
        else:
            self.mark_teacher_failed(message, response or 'SMS provider rejected the request.')


    def claim_next_emergency_message(self):
        now = timezone.now()
        with transaction.atomic():
            # If any recipient row for this campaign/phone has already been
            # accepted by the provider, never send another copy to that phone.
            # This also protects campaigns created before number de-duplication
            # was added, including when an earlier attempt failed and a later
            # sibling row succeeded.
            already_sent_to_number = EmergencySmsRecipient.objects.filter(
                campaign_id=OuterRef('campaign_id'),
                phone_number=OuterRef('phone_number'),
                status=EmergencySmsRecipient.STATUS_SENT,
            ).exclude(pk=OuterRef('pk'))
            (
                EmergencySmsRecipient.objects
                .filter(status__in=[
                    EmergencySmsRecipient.STATUS_PENDING,
                    EmergencySmsRecipient.STATUS_FAILED,
                ])
                .annotate(already_sent=Exists(already_sent_to_number))
                .filter(already_sent=True)
                .update(
                    status=EmergencySmsRecipient.STATUS_DUPLICATE,
                    next_attempt_at=None,
                    last_error='Skipped: another recipient record in this campaign already sent to the same phone number.',
                )
            )

            message = (
                EmergencySmsRecipient.objects.select_for_update()
                .select_related('campaign')
                .filter(status__in=[EmergencySmsRecipient.STATUS_PENDING, EmergencySmsRecipient.STATUS_FAILED],
                        attempts__lt=self.max_attempts)
                .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
                .order_by('created_at')
                .first()
            )
            if message is None:
                return None
            message.status = EmergencySmsRecipient.STATUS_SENDING
            message.attempts += 1
            message.next_attempt_at = now + timedelta(minutes=self.claim_minutes)
            message.save(update_fields=['status', 'attempts', 'next_attempt_at'])
            return message

    def claim_next_emergency_batch(self):
        """Atomically claim a small batch from one campaign for one-to-many delivery."""
        now = timezone.now()
        ready = Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
        eligible_statuses = [
            EmergencySmsRecipient.STATUS_PENDING,
            EmergencySmsRecipient.STATUS_FAILED,
        ]
        with transaction.atomic():
            already_sent_to_number = EmergencySmsRecipient.objects.filter(
                campaign_id=OuterRef('campaign_id'),
                phone_number=OuterRef('phone_number'),
                status=EmergencySmsRecipient.STATUS_SENT,
            ).exclude(pk=OuterRef('pk'))
            (
                EmergencySmsRecipient.objects
                .filter(status__in=eligible_statuses)
                .annotate(already_sent=Exists(already_sent_to_number))
                .filter(already_sent=True)
                .update(
                    status=EmergencySmsRecipient.STATUS_DUPLICATE,
                    next_attempt_at=None,
                    last_error='Skipped: another recipient record in this campaign already sent to the same phone number.',
                )
            )

            first = (
                EmergencySmsRecipient.objects
                .filter(status__in=eligible_statuses, attempts__lt=self.max_attempts)
                .filter(ready)
                .order_by('created_at')
                .first()
            )
            if first is None:
                return []

            candidates = list(
                EmergencySmsRecipient.objects.select_for_update()
                .select_related('campaign')
                .filter(
                    campaign_id=first.campaign_id,
                    status__in=eligible_statuses,
                    attempts__lt=self.max_attempts,
                )
                .filter(ready)
                .order_by('created_at')[:self.emergency_batch_size * 2]
            )
            recipients = []
            seen_numbers = set()
            for recipient in candidates:
                normalized = normalize_sms_number(recipient.phone_number)
                if not normalized:
                    recipient.status = EmergencySmsRecipient.STATUS_FAILED
                    recipient.next_attempt_at = None
                    recipient.last_error = 'Invalid phone number; not submitted to provider.'
                    recipient.save(update_fields=['status', 'next_attempt_at', 'last_error'])
                    continue
                if normalized in seen_numbers:
                    recipient.status = EmergencySmsRecipient.STATUS_DUPLICATE
                    recipient.next_attempt_at = None
                    recipient.last_error = 'Skipped: duplicate phone number in the same campaign.'
                    recipient.save(update_fields=['status', 'next_attempt_at', 'last_error'])
                    continue
                seen_numbers.add(normalized)
                recipient.status = EmergencySmsRecipient.STATUS_SENDING
                recipient.attempts += 1
                recipient.next_attempt_at = now + timedelta(minutes=self.claim_minutes)
                recipient.save(update_fields=['status', 'attempts', 'next_attempt_at'])
                recipients.append(recipient)
                if len(recipients) >= self.emergency_batch_size:
                    break
            return recipients

    def deliver_emergency_batch(self, messages):
        """Send one campaign batch and reconcile each provider result separately."""
        if not messages:
            return

        campaign_message = messages[0].campaign.message
        try:
            results = send_bulk_sms(
                [message.phone_number for message in messages],
                campaign_message,
            )
        except Exception as exc:
            detail = str(exc) or 'GreenWeb bulk request failed.'
            for message in messages:
                EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                    status=EmergencySmsRecipient.STATUS_UNKNOWN,
                    next_attempt_at=None,
                    last_error=detail[:1000],
                    provider_response=detail[:1000],
                )
            return

        now = timezone.now()
        for message in messages:
            normalized = normalize_sms_number(message.phone_number)
            result = results.get(normalized) if normalized else None
            if not result:
                detail = 'Provider response did not include a conclusive result for this recipient.'
                EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                    status=EmergencySmsRecipient.STATUS_UNKNOWN,
                    next_attempt_at=None,
                    last_error=detail,
                    provider_response=detail,
                )
                continue

            status = result.get('status')
            provider_detail = result.get('statusmsg', '')
            if status == 'SENT':
                EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                    status=EmergencySmsRecipient.STATUS_SENT,
                    sent_at=now,
                    next_attempt_at=None,
                    last_error='',
                    provider_response=provider_detail[:1000],
                )
                EmergencySmsLog.objects.create(
                    sms_segments=message.sms_segments,
                    sent_at=now,
                )
            elif status == 'FAILED':
                EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                    status=EmergencySmsRecipient.STATUS_FAILED,
                    next_attempt_at=(
                        now + timedelta(minutes=self.retry_minutes)
                        if message.attempts < self.max_attempts
                        else None
                    ),
                    last_error=provider_detail[:1000] or 'GreenWeb rejected this recipient.',
                    provider_response=provider_detail[:1000],
                )
            else:
                EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                    status=EmergencySmsRecipient.STATUS_UNKNOWN,
                    next_attempt_at=None,
                    last_error='Provider returned an unrecognized delivery status.',
                    provider_response=provider_detail[:1000],
                )

    def deliver_emergency(self, message):
        try:
            success, response = send_sms(message.phone_number, message.campaign.message)
        except Exception as exc:
            success, response = False, str(exc)

        if success:
            EmergencySmsLog.objects.create(sms_segments=message.sms_segments, sent_at=timezone.now())
            EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                status=EmergencySmsRecipient.STATUS_SENT,
                sent_at=timezone.now(),
                next_attempt_at=None,
                last_error='',
                provider_response=str(response)[:1000],
            )
            return

        detail = str(response or 'SMS provider rejected the request.')
        if 'network connection error' in detail.lower() or 'connection' in detail.lower() or 'timeout' in detail.lower() or 'ssl' in detail.lower():
            # The provider may have accepted the message before the connection failed.
            # Hold for manual reconciliation instead of sending a possible duplicate.
            EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                status=EmergencySmsRecipient.STATUS_UNKNOWN,
                next_attempt_at=None,
                last_error=detail[:1000],
                provider_response=detail[:1000],
            )
        else:
            EmergencySmsRecipient.objects.filter(pk=message.pk).update(
                status=EmergencySmsRecipient.STATUS_FAILED,
                next_attempt_at=(timezone.now() + timedelta(minutes=self.retry_minutes)
                                 if message.attempts < self.max_attempts else None),
                last_error=detail[:1000],
                provider_response=detail[:1000],
            )

    def mark_teacher_failed(self, message, error):
        TeacherAbsenceSms.objects.filter(pk=message.pk).update(
            status=TeacherAbsenceSms.STATUS_FAILED,
            next_attempt_at=(
                timezone.now() + timedelta(minutes=self.retry_minutes)
                if message.attempts < self.max_attempts
                else None
            ),
            last_error=str(error)[:1000],
        )
