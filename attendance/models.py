from django.db import models
from django.contrib.auth.models import User


class Teacher(models.Model):
    EMPLOYMENT_FULL = 'full'
    EMPLOYMENT_PART = 'part'
    EMPLOYMENT_CHOICES = [
        (EMPLOYMENT_FULL, 'Full-time'),
        (EMPLOYMENT_PART, 'Part-time'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, null=True, blank=True)
    name = models.CharField(max_length=100)
    mobile = models.CharField(max_length=15, blank=True)
    assigned_classes = models.CharField(max_length=255, blank=True, default="")
    employment_type = models.CharField(
        max_length=10,
        choices=EMPLOYMENT_CHOICES,
        default=EMPLOYMENT_FULL,
    )

    def get_class_list(self):
        """Returns this teacher's assigned classes as a clean, de-duplicated list."""
        if not self.assigned_classes:
            return []
        seen = []
        for part in self.assigned_classes.split(','):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return seen

    def __str__(self):
        classes = ", ".join(self.get_class_list())
        label = dict(self.EMPLOYMENT_CHOICES).get(self.employment_type, '')
        base = f"{self.name} ({classes})" if classes else self.name
        return f"{base} [{label}]" if label else base


class Student(models.Model):
    roll_no = models.CharField(max_length=20)
    name = models.CharField(max_length=150)
    class_name = models.CharField(max_length=20)
    section = models.CharField(max_length=10, blank=True, default="")
    parent_mobile = models.CharField(max_length=15, blank=True, default="")

    class Meta:
        unique_together = ('class_name', 'section', 'roll_no')
        ordering = ['class_name', 'section', 'roll_no']

    def __str__(self):
        return f"{self.roll_no} - {self.name} (Class {self.class_name}{self.section})"


class Attendance(models.Model):
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    date = models.DateField()
    is_present = models.BooleanField(default=True)

    class Meta:
        unique_together = ('student', 'date')
        ordering = ['-date']

    def __str__(self):
        status = "Present" if self.is_present else "Absent"
        return f"{self.student} - {self.date} - {status}"


class AbsenceSms(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    sms_segments = models.PositiveIntegerField(default=1, help_text='Estimated billable SMS segments for this message.')
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['student', 'date'], name='unique_absence_sms_per_day'),
        ]
        indexes = [
            models.Index(fields=['status', 'created_at'], name='sms_status_created_idx'),
            models.Index(fields=['status', 'sent_at'], name='sms_status_sent_idx'),
        ]
        ordering = ['created_at']

    def __str__(self):
        return f"Absence SMS - {self.student} - {self.date} - {self.status}"


class TeacherAbsenceSms(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
    ]

    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE)
    date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    sms_segments = models.PositiveIntegerField(default=1, help_text='Estimated billable SMS segments for this message.')
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['teacher', 'date'], name='unique_teacher_absence_sms_per_day'),
        ]
        indexes = [
            models.Index(fields=['status', 'created_at'], name='teacher_sms_created_idx'),
            models.Index(fields=['status', 'sent_at'], name='teacher_sms_sent_idx'),
        ]
        ordering = ['created_at']

    def __str__(self):
        return f"Teacher absence SMS - {self.teacher} - {self.date} - {self.status}"


class TeacherAttendance(models.Model):
    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE)
    date = models.DateField()
    is_present = models.BooleanField(default=True)

    class Meta:
        unique_together = ('teacher', 'date')
        ordering = ['-date']

    def __str__(self):
        status = "Present" if self.is_present else "Absent"
        return f"{self.teacher.name} - {self.date} - {status}"


class EmergencySmsLog(models.Model):
    """One record for each successfully sent emergency SMS recipient."""

    sms_segments = models.PositiveIntegerField(default=1)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['sent_at'], name='emergency_sms_sent_idx'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"Emergency SMS sent ({self.sms_segments} segment(s))"


class EmergencySmsCampaign(models.Model):
    STATUS_QUEUED = 'queued'
    STATUS_CHOICES = [(STATUS_QUEUED, 'Queued')]

    message = models.TextField()
    target_type = models.CharField(max_length=32)
    target_label = models.CharField(max_length=120, blank=True, default='')
    total_recipients = models.PositiveIntegerField(default=0)
    skipped_no_phone = models.PositiveIntegerField(default=0)
    sms_segments_per_recipient = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Bulk SMS campaign #{self.pk}"


class EmergencySmsRecipient(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_SENDING = 'sending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_UNKNOWN = 'unknown'
    STATUS_DUPLICATE = 'duplicate'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENDING, 'Sending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_UNKNOWN, 'Delivery unknown - check provider'),
        (STATUS_DUPLICATE, 'Skipped duplicate number'),
    ]

    campaign = models.ForeignKey(EmergencySmsCampaign, on_delete=models.CASCADE, related_name='recipients')
    phone_number = models.CharField(max_length=20)
    recipient_type = models.CharField(max_length=12)
    recipient_id = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    provider_response = models.TextField(blank=True, default='')
    sms_segments = models.PositiveIntegerField(default=1)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'next_attempt_at'], name='emergency_queue_idx'),
            models.Index(fields=['campaign', 'status'], name='emergency_campaign_status_idx'),
        ]
        ordering = ['created_at']

    def __str__(self):
        return f"Campaign #{self.campaign_id} to {self.phone_number}: {self.status}"
