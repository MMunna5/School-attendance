from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db import transaction
from django.shortcuts import redirect, render
from .models import (
    EmergencySmsCampaign, EmergencySmsRecipient, Student, Teacher,
)
from .sms_utils import append_school_name, normalize_sms_number, sms_segment_count


def _is_admin(user):
    return user.is_staff


@login_required
@user_passes_test(_is_admin)
def emergency_sms(request):
    """Queue a durable bulk SMS campaign; the background worker performs delivery."""
    classes = list(Student.objects.exclude(class_name="").values_list(
        "class_name", flat=True
    ).distinct().order_by("class_name"))
    students = Student.objects.order_by("class_name", "section", "roll_no")
    selected_class = request.POST.get("class_name", "") if request.method == "POST" else request.GET.get("class_name", "")
    target_type = request.POST.get("target_type", "all") if request.method == "POST" else request.GET.get("target_type", "all")
    selected_student_ids = request.POST.getlist("student_ids") if request.method == "POST" else []

    if request.method == "POST":
        message_text = request.POST.get("message", "").strip()
        valid_types = {"all", "class", "student", "teachers", "all_with_teachers"}
        if target_type not in valid_types:
            messages.error(request, "Please choose a valid recipient group.")
        elif not message_text:
            messages.error(request, "Please write a notice before sending.")
        elif len(message_text) > 1000:
            messages.error(request, "Notice must be 1000 characters or fewer.")
        else:
            student_qs = Student.objects.all()
            teacher_qs = Teacher.objects.all()
            if target_type == "all":
                teacher_qs = Teacher.objects.none()
            elif target_type == "class":
                if selected_class not in classes:
                    messages.error(request, "Please choose a valid class.")
                    return _render_form(request, classes, students, selected_class, target_type, selected_student_ids, message_text)
                student_qs = student_qs.filter(class_name=selected_class)
                teacher_qs = Teacher.objects.none()
            elif target_type == "student":
                valid_ids = []
                for value in selected_student_ids:
                    try:
                        valid_ids.append(int(value))
                    except (TypeError, ValueError):
                        continue
                student_qs = student_qs.filter(pk__in=set(valid_ids))
                teacher_qs = Teacher.objects.none()
                if not valid_ids or not student_qs.exists():
                    messages.error(request, "Please search for and select at least one valid student.")
                    return _render_form(request, classes, students, selected_class, target_type, selected_student_ids, message_text)
            elif target_type == "teachers":
                student_qs = Student.objects.none()

            raw_recipients = (
                [(s.parent_mobile, "student", s.pk) for s in student_qs.iterator()]
                + [(t.mobile, "teacher", t.pk) for t in teacher_qs.iterator()]
            )
            recipients_before_deduplication = [
                (phone.strip(), kind, rid)
                for phone, kind, rid in raw_recipients
                if phone and phone.strip()
            ]
            missing_phone = len(raw_recipients) - len(recipients_before_deduplication)

            # A guardian number may be shared by siblings. Send one copy of
            # the same campaign to each unique destination, not one per student.
            unique_recipients = {}
            for phone, kind, rid in recipients_before_deduplication:
                canonical_number = normalize_sms_number(phone)
                dedupe_key = canonical_number or phone
                unique_recipients.setdefault(dedupe_key, (phone, kind, rid))
            recipients = list(unique_recipients.values())
            duplicate_numbers = len(recipients_before_deduplication) - len(recipients)

            if not recipients:
                messages.error(request, "No recipients with a mobile number were found.")
            else:
                full_message = append_school_name(message_text, short_if_over_159=False)
                segments = sms_segment_count(full_message)
                with transaction.atomic():
                    campaign = EmergencySmsCampaign.objects.create(
                        message=full_message,
                        target_type=target_type,
                        target_label=selected_class if target_type == "class" else target_type,
                        total_recipients=len(recipients),
                        skipped_no_phone=missing_phone,
                        sms_segments_per_recipient=segments,
                    )
                    EmergencySmsRecipient.objects.bulk_create([
                        EmergencySmsRecipient(
                            campaign=campaign,
                            phone_number=phone,
                            recipient_type=kind,
                            recipient_id=rid,
                            sms_segments=segments,
                        )
                        for phone, kind, rid in recipients
                    ], batch_size=500)
                messages.success(
                    request,
                    f"Campaign #{campaign.pk} queued: {len(recipients)} SMS recipient(s). "
                    f"{missing_phone} skipped (no mobile), {duplicate_numbers} duplicate number(s) skipped. "
                    "Delivery will continue in the background."
                )
                return redirect("emergency_sms")

    return _render_form(request, classes, students, selected_class, target_type, selected_student_ids, "")


def _render_form(request, classes, students, selected_class, target_type, selected_student_ids, message_text):
    recent_campaigns = EmergencySmsCampaign.objects.all()[:10]
    campaign_rows = []
    for campaign in recent_campaigns:
        counts = {
            status: campaign.recipients.filter(status=status).count()
            for status, _label in EmergencySmsRecipient.STATUS_CHOICES
        }
        campaign_rows.append({"campaign": campaign, "counts": counts})
    return render(request, "attendance/emergency_sms.html", {
        "classes": classes,
        "students": students,
        "school_full_name": getattr(settings, "SCHOOL_FULL_NAME", "School"),
        "selected_class": selected_class,
        "target_type": target_type if target_type in {"all", "class", "student", "teachers", "all_with_teachers"} else "all",
        "selected_student_ids": selected_student_ids,
        "message_text": message_text,
        "campaign_rows": campaign_rows,
    })
