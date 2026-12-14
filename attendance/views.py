import logging
import datetime

from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.contrib.auth import update_session_auth_hash
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.core.paginator import Paginator
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum, Q
import time
from django.conf import settings
from .models import AbsenceSms, TeacherAbsenceSms, EmergencySmsLog, Teacher, Student, Attendance, TeacherAttendance
from django.urls import reverse
from .sms_utils import (
    build_absent_message,
    build_teacher_absent_message,
    send_sms,
    clean_phone_for_storage,
)
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side

logger = logging.getLogger(__name__)


def local_today():
    """
    The one correct way to get 'today' in this app.
    timezone.now().date() returns the UTC calendar date, which is WRONG
    for roughly 00:00-05:59 Bangladesh time (UTC+6) -- during that window
    the UTC date is still the previous day. Always go through
    timezone.localtime() first so attendance/date logic uses the
    school's actual local date.
    """
    return timezone.localtime(timezone.now()).date()


# Expected Excel column headers (in order) for the two bulk-upload forms.
# These must exactly match (case/whitespace-insensitive) the header row
# shown to the admin in student_upload.html / teacher_upload.html.
STUDENT_EXCEL_HEADERS = ["Roll", "Name", "Class", "Section", "Session", "Phone"]
TEACHER_EXCEL_HEADERS = ["Name", "Number", "Class"]


def send_absent_sms(people, message_builder, date_str, number_getter, message_kwargs_getter=None):
    """Send absence alerts sequentially with one retry to avoid rate-limit failures."""
    people_with_numbers = [person for person in people if number_getter(person)]
    people_without_numbers = [f"{person.name} (no phone)" for person in people if not number_getter(person)]

    if not people_with_numbers:
        return 0, people_without_numbers

    results = []
    for index, person in enumerate(people_with_numbers):
        success = False
        try:
            message_kwargs = message_kwargs_getter(person) if message_kwargs_getter else {}
            message = message_builder(person.name, date_str, **message_kwargs)
            for attempt in range(2):
                success, _ = send_sms(number_getter(person), message)
                if success or attempt == 1:
                    break
                time.sleep(1)
        except Exception:
            success = False
        results.append(person.name if success else None)
        if index < len(people_with_numbers) - 1:
            time.sleep(1)

    sent_count = sum(1 for result in results if result)
    failed = people_without_numbers + [
        person.name for person, result in zip(people_with_numbers, results) if not result
    ]
    return sent_count, failed


def is_admin(user):
    return user.is_staff


def check_header(header_row, expected_headers):
    """
    Compares the first row of an uploaded Excel file against the expected
    column headers (case/whitespace-insensitive, order matters).
    Returns None if it matches, otherwise a human-readable error message.
    """
    cells = list(header_row) if header_row else []
    actual = []
    for i in range(len(expected_headers)):
        cell = cells[i] if i < len(cells) else None
        actual.append(str(cell).strip().lower() if cell is not None else "")
    expected = [h.strip().lower() for h in expected_headers]

    if actual != expected:
        expected_display = ", ".join(expected_headers)
        return (
            f"Header row is not in the correct format. The first row must have "
            f"these exact columns, in this order: {expected_display}. "
            f"Please fix the header and upload again."
        )
    return None


def get_class_choices():
    import re

    names = set()
    for c in Student.objects.values_list('class_name', flat=True):
        if c is None:
            continue
        cleaned = str(c).strip()
        if cleaned:
            names.add(cleaned)

    def sort_key(name):
        s = str(name).strip()
        low = s.lower()

        if low.startswith(('play', 'nursery', 'kg', 'pre')):
            group = 0
        elif any(ch.isdigit() for ch in s):
            group = 1
        else:
            group = 2

        m = re.search(r'(\d+)', s)
        num = int(m.group(1)) if m else 0
        return (group, num, low)

    return sorted(names, key=sort_key)


def get_section_choices():
    return list(
        Student.objects.exclude(section='').values_list('section', flat=True).distinct().order_by('section')
    )


def build_choice_options(values, selected_value):
    return [{'value': v, 'is_selected': (str(v) == str(selected_value))} for v in values]


def build_choice_options_multi(values, selected_values):
    selected_set = {str(v) for v in selected_values}
    return [{'value': v, 'is_selected': (str(v) in selected_set)} for v in values]


def get_report_date(value):
    """Return a valid report date, falling back to today for malformed input."""
    parsed = parse_date((value or '').strip())
    return parsed or local_today()


def get_class_attendance_statuses(class_names, date):
    student_counts = {
        row['class_name']: row['total']
        for row in Student.objects.filter(class_name__in=class_names)
        .values('class_name')
        .annotate(total=Count('id'))
    }
    attendance_counts = {
        row['student__class_name']: row['total']
        for row in Attendance.objects.filter(
            student__class_name__in=class_names,
            date=date,
        )
        .values('student__class_name')
        .annotate(total=Count('student_id'))
    }
    return [
        {
            'name': class_name,
            'student_count': student_counts.get(class_name, 0),
            'attendance_count': attendance_counts.get(class_name, 0),
            'is_complete': (
                student_counts.get(class_name, 0) > 0
                and attendance_counts.get(class_name, 0) == student_counts.get(class_name, 0)
            ),
        }
        for class_name in class_names
    ]


@login_required
def dashboard(request):
    teacher = Teacher.objects.filter(user=request.user).first()
    total_students = 0
    present_count = 0
    absent_count = 0
    today = local_today()
    teacher_classes = []

    if teacher:
        teacher_classes = teacher.get_class_list()
        students = Student.objects.filter(class_name__in=teacher_classes)
        total_students = students.count()
        attendance_totals = Attendance.objects.filter(
            student__class_name__in=teacher_classes,
            date=today,
        ).aggregate(
            present=Count('id', filter=Q(is_present=True)),
            absent=Count('id', filter=Q(is_present=False)),
        )
        present_count = attendance_totals['present'] or 0
        absent_count = attendance_totals['absent'] or 0

    if request.user.is_staff:
        admin_totals = Attendance.objects.filter(date=today).aggregate(
            present=Count('id', filter=Q(is_present=True)),
            absent=Count('id', filter=Q(is_present=False)),
        )
        admin_present = admin_totals['present'] or 0
        admin_absent = admin_totals['absent'] or 0
        admin_total = Student.objects.count()
    else:
        admin_present = admin_absent = admin_total = 0

    return render(request, 'attendance/dashboard.html', {
        'teacher': teacher,
        'teacher_classes': teacher_classes,
        'total_students': total_students,
        'present_count': present_count,
        'absent_count': absent_count,
        'today': today,
        'admin_present': admin_present,
        'admin_absent': admin_absent,
        'admin_total': admin_total,
    })


@login_required
def change_password(request):
    error = None
    success = False

    if request.method == 'POST':
        old_password = request.POST.get('old_password', '')
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not request.user.check_password(old_password):
            error = "Current password is incorrect."
        elif len(new_password) < 4:
            error = "New password must be at least 4 characters."
        elif new_password != confirm_password:
            error = "New passwords do not match."
        else:
            request.user.set_password(new_password)
            request.user.save()
            update_session_auth_hash(request, request.user)
            success = True

    return render(request, 'attendance/change_password.html', {'error': error, 'success': success})


@login_required
def mark_attendance(request):
    teacher = Teacher.objects.filter(user=request.user).first()
    is_admin_user = request.user.is_staff
    selected_class = request.GET.get('class', '').strip()

    if not is_admin_user and not teacher:
        return render(request, 'attendance/mark_attendance.html', {
            'error': 'Your account is not linked to any teacher. Ask admin to link it.',
            'is_admin_user': False,
            'today': local_today(),
        })

    if is_admin_user:
        class_choices = get_class_choices()
    else:
        class_choices = teacher.get_class_list()
        if not class_choices:
            return render(request, 'attendance/mark_attendance.html', {
                'error': 'No class has been assigned to you yet. Please ask the admin to assign one.',
                'is_admin_user': False,
                'today': local_today(),
            })

    show_class_selector = is_admin_user or len(class_choices) > 1

    if not is_admin_user and len(class_choices) == 1:
        current_class = class_choices[0]
    elif selected_class in class_choices:
        current_class = selected_class
    else:
        current_class = None

    all_classes = [{'name': c, 'is_selected': (c == current_class)} for c in class_choices]

    def load_students(class_name):
        if is_admin_user:
            return Student.objects.filter(class_name=class_name).order_by('section', 'roll_no')
        return Student.objects.filter(class_name=class_name).order_by('roll_no')

    students = load_students(current_class) if current_class else Student.objects.none()

    today = local_today()
    already_marked = False
    if current_class:
        already_marked = Attendance.objects.filter(
            student__class_name=current_class, date=today
        ).exists()

    saved = False
    sms_queued_count = 0
    sms_warning = None

    if request.method == 'POST' and current_class:
        post_class = request.POST.get('class', '').strip()
        if post_class and post_class in class_choices and post_class != current_class:
            current_class = post_class
            students = load_students(current_class)
            all_classes = [{'name': c, 'is_selected': (c == current_class)} for c in class_choices]
            already_marked = Attendance.objects.filter(
                student__class_name=current_class, date=today
            ).exists()

        # Teacher: only once. Admin: always can edit (superpower)
        can_submit = is_admin_user or not already_marked

        if can_submit:
            # Snapshot the roster once so we never iterate a queryset that
            # could be re-evaluated (and change) mid-request.
            students = list(students)
            expected_total = len(students)

            with transaction.atomic():
                # Lock any existing rows for this class/day so two
                # concurrent submits (e.g. a teacher and an admin, or a
                # double-click) can't race each other into a partial save.
                existing = {
                    a.student_id: a
                    for a in Attendance.objects.select_for_update().filter(
                        student__class_name=current_class, date=today
                    )
                }

                newly_absent_students = []
                to_create = []
                to_update = []

                for student in students:
                    status = request.POST.get(f'att_{student.id}', 'present')
                    is_present = status == 'present'

                    if student.id in existing:
                        att = existing[student.id]
                        if att.is_present != is_present:
                            att.is_present = is_present
                            to_update.append(att)
                            # Queue an alert only when Admin changes Present -> Absent.
                            # Absent -> Present must never send an SMS.
                            if not is_present:
                                newly_absent_students.append(student)
                    else:
                        to_create.append(Attendance(
                            student=student,
                            date=today,
                            is_present=is_present
                        ))
                        if not is_present:
                            newly_absent_students.append(student)

                if to_create:
                    Attendance.objects.bulk_create(to_create, ignore_conflicts=True)
                if to_update:
                    Attendance.objects.bulk_update(to_update, ['is_present'])

                attendance_count = Attendance.objects.filter(
                    student__class_name=current_class,
                    date=today,
                ).count()
                class_student_count = Student.objects.filter(class_name=current_class).count()

                if attendance_count != expected_total:
                    # This should never happen -- if it does, we want it in the
                    # logs immediately instead of silently showing "not marked"
                    # later in Attendance History.
                    logger.error(
                        "Attendance save mismatch for class=%s date=%s: "
                        "expected %s students, %s attendance rows exist after save.",
                        current_class, today, expected_total, attendance_count,
                    )

                # Attendance and its SMS outbox records must commit together.
                # Otherwise a database error after saving attendance but before
                # inserting the SMS could permanently lose the notification.
                if class_student_count and attendance_count == class_student_count:
                    existing_sms = set(
                        AbsenceSms.objects.filter(
                            student__in=newly_absent_students, date=today
                        ).values_list('student_id', flat=True)
                    )
                    new_sms = [
                        AbsenceSms(student=s, date=today)
                        for s in newly_absent_students if s.id not in existing_sms
                    ]
                    if new_sms:
                        queued = AbsenceSms.objects.bulk_create(new_sms, ignore_conflicts=True)
                        sms_queued_count = len(queued)

                    attendance_complete = True
                else:
                    attendance_complete = False

            saved = True
            already_marked = True
            if not attendance_complete:
                sms_warning = "Attendance was saved, but SMS was not sent because the class attendance is incomplete."

    # Teacher sees locked, Admin always editable
    show_as_locked = already_marked and not is_admin_user

    class_statuses = get_class_attendance_statuses(class_choices, today)
    attendance_map = {}
    if current_class:
        attendance_map = {
            a.student_id: a.is_present
            for a in Attendance.objects.filter(student__class_name=current_class, date=today)
        }

    # Show the latest five active attendance dates for this class.
    # "Active" means at least one attendance record exists for the class.
    # Today is excluded because its status is shown by the attendance controls.
    history_dates = []
    history_map = {}
    if current_class and students:
        history_dates = list(
            Attendance.objects.filter(
                student__in=students,
                date__lt=today,
            ).values_list('date', flat=True).distinct().order_by('-date')[:5]
        )
        history_dates.reverse()
        history_records = Attendance.objects.filter(
            student__in=students,
            date__in=history_dates,
        ).values_list('student_id', 'date', 'is_present')
        history_map = {
            (student_id, attendance_date): is_present
            for student_id, attendance_date, is_present in history_records
        }

    student_rows = [
        {
            'student': s,
            'is_marked': s.id in attendance_map,
            'is_present': attendance_map.get(s.id, True),
            'present_checked': 'checked' if s.id not in attendance_map or attendance_map[s.id] else '',
            'absent_checked': 'checked' if s.id in attendance_map and not attendance_map[s.id] else '',
            'history': [
                {
                    'date': history_date,
                    'day': history_date.strftime('%a'),
                    # Check for a recorded value before interpreting it.
                    # Missing dates must display as "none", not raise KeyError.
                    'status': (
                        'present' if history_map.get((s.id, history_date)) is True
                        else 'absent' if history_map.get((s.id, history_date)) is False
                        else 'none'
                    ),
                }
                for history_date in history_dates
            ],
        }
        for s in students
    ]

    if already_marked and current_class:
        present_count = Attendance.objects.filter(
            student__class_name=current_class, date=today, is_present=True
        ).count()
        absent_count = Attendance.objects.filter(
            student__class_name=current_class, date=today, is_present=False
        ).count()
    else:
        present_count = 0
        absent_count = 0

    return render(request, 'attendance/mark_attendance.html', {
        'teacher': teacher,
        'students': students,
        'student_rows': student_rows,
        'today': today,
        'saved': saved,
        'sms_queued_count': sms_queued_count,
        'sms_warning': sms_warning,
        'is_admin_user': is_admin_user,
        'show_class_selector': show_class_selector,
        'all_classes': all_classes,
        'class_statuses': class_statuses,
        'current_class': current_class,
        'already_marked': show_as_locked,
        'class_has_attendance': already_marked,
        'present_count': present_count,
        'absent_count': absent_count,
        'total_students': len(students) if isinstance(students, list) else students.count(),
    })

@login_required
@user_passes_test(is_admin)
def student_list(request):
    query = request.GET.get('q', '').strip()
    class_filter = request.GET.get('class', '').strip()

    class_names = get_class_choices()
    all_classes = [{'name': c, 'is_selected': (str(c) == class_filter)} for c in class_names]
    students = Student.objects.all().order_by('class_name', 'section', 'roll_no')
    if class_filter:
        students = students.filter(class_name=class_filter)
    if query:
        students = students.filter(name__icontains=query)

    total_count = students.count()

    paginator = Paginator(students, 50)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    return render(request, 'attendance/student_list.html', {
        'students': page_obj,
        'total_count': total_count,
        'query': query,
        'class_filter': class_filter,
        'all_classes': all_classes,
        'return_url': request.get_full_path(),
    })


@login_required
@user_passes_test(is_admin)
def student_add(request):
    error = None
    if request.method == 'POST':
        try:
            Student.objects.create(
                roll_no=request.POST.get('roll_no', '').strip(),
                name=request.POST.get('name', '').strip(),
                class_name=request.POST.get('class_name', '').strip(),
                section=request.POST.get('section', '').strip(),
                parent_mobile=clean_phone_for_storage(request.POST.get('parent_mobile', '')),
            )
            return redirect('student_list')
        except IntegrityError:
            error = "A student with this Roll Number already exists in this Class/Section. Please check and try again."

    return render(request, 'attendance/student_form.html', {
        'mode': 'Add',
        'error': error,
        'class_options': build_choice_options(get_class_choices(), ''),
        'section_options': build_choice_options(get_section_choices(), ''),
    })


@login_required
@user_passes_test(is_admin)
def student_edit(request, student_id):
    student = get_object_or_404(Student, id=student_id)
    error = None
    if request.method == 'POST':
        try:
            student.roll_no = request.POST.get('roll_no', '').strip()
            student.name = request.POST.get('name', '').strip()
            student.class_name = request.POST.get('class_name', '').strip()
            student.section = request.POST.get('section', '').strip()
            student.parent_mobile = clean_phone_for_storage(request.POST.get('parent_mobile', ''))
            student.save()
            return redirect('student_list')
        except IntegrityError:
            error = "A student with this Roll Number already exists in this Class/Section. Please check and try again."

    return render(request, 'attendance/student_form.html', {
        'mode': 'Edit',
        'student': student,
        'error': error,
        'class_options': build_choice_options(get_class_choices(), student.class_name),
        'section_options': build_choice_options(get_section_choices(), student.section),
    })


@login_required
@user_passes_test(is_admin)
def student_delete(request, student_id):
    student = get_object_or_404(Student, id=student_id)
    next_url = request.POST.get('next') or request.GET.get('next', '')
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = reverse('student_list')

    if request.method == 'POST':
        student.delete()
        return redirect(next_url)

    return render(request, 'attendance/student_confirm_delete.html', {
        'student': student,
        'next_url': next_url,
    })


@login_required
@user_passes_test(is_admin)
def class_delete(request, class_name):
    students = Student.objects.filter(class_name=class_name)
    count = students.count()

    if request.method == 'POST':
        students.delete()
        return redirect('student_list')

    return render(request, 'attendance/class_confirm_delete.html', {
        'class_name': class_name,
        'count': count,
    })


@login_required
@user_passes_test(is_admin)
def student_upload(request):
    file_results = []

    if request.method == 'POST' and request.FILES.getlist('excel_file'):
        for excel_file in request.FILES.getlist('excel_file'):

            if not excel_file.name.lower().endswith('.xlsx'):
                file_results.append({
                    "filename": excel_file.name,
                    "error": "This is not an .xlsx file. Please save it as an Excel (.xlsx) file and try again.",
                })
                continue

            try:
                wb = openpyxl.load_workbook(excel_file, data_only=True, read_only=True)
                ws = wb.active
                rows = list(ws.iter_rows(values_only=True))
                wb.close()
            except Exception:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "Could not open this file. It may be corrupted, password-protected, or not a real Excel file.",
                })
                continue

            if not rows:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "This file appears to be empty (only a header row, or no rows at all).",
                })
                continue

            header_error = check_header(rows[0], STUDENT_EXCEL_HEADERS)
            if header_error:
                file_results.append({
                    "filename": excel_file.name,
                    "error": header_error,
                })
                continue

            if len(rows) < 2:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "This file appears to be empty (only a header row, or no rows at all).",
                })
                continue

            parsed_rows = {}
            skipped = 0
            detected_classes = set()

            for row in rows[1:]:
                # Ignore completely blank/empty rows silently
                if not row or not any(cell is not None and str(cell).strip() != "" for cell in row):
                    continue

                if len(row) < 3:
                    skipped += 1
                    continue

                roll_raw = row[0]
                name_raw = row[1]
                class_raw = row[2]
                section_raw = row[3] if len(row) > 3 and row[3] is not None else ""
                phone_raw = row[5] if len(row) > 5 and row[5] is not None else ""

                roll_str = str(roll_raw).strip() if roll_raw is not None else ""
                if roll_str.endswith(".0"):
                    roll_str = roll_str[:-2]

                class_str = str(class_raw).strip() if class_raw is not None else ""
                if class_str.endswith(".0"):
                    class_str = class_str[:-2]

                name_str = str(name_raw).strip() if name_raw is not None else ""
                section_str = str(section_raw).strip()
                if section_str.endswith(".0"):
                    section_str = section_str[:-2]

                phone_str = clean_phone_for_storage(phone_raw)

                if not roll_str or not name_str or not class_str:
                    skipped += 1
                    continue

                key = (class_str, section_str, roll_str)
                parsed_rows[key] = {
                    "roll_no": roll_str,
                    "class_name": class_str,
                    "section": section_str,
                    "name": name_str,
                    "parent_mobile": phone_str,
                }
                detected_classes.add(f"{class_str}{section_str}")

            if not parsed_rows:
                file_results.append({
                    "filename": excel_file.name,
                    "error": f"No valid rows found. All {skipped} row(s) were missing a Roll, Name, or Class value.",
                })
                continue

            # Batch lookup existing students for detected classes in 1 query
            classes_in_file = {k[0] for k in parsed_rows.keys()}
            existing_students = {
                (s.class_name, s.section, s.roll_no): s
                for s in Student.objects.filter(class_name__in=classes_in_file)
            }

            to_create = []
            to_update = []
            created = 0
            updated = 0

            for key, data in parsed_rows.items():
                if key in existing_students:
                    s = existing_students[key]
                    changed = False
                    if s.name != data["name"]:
                        s.name = data["name"]
                        changed = True
                    if s.parent_mobile != data["parent_mobile"]:
                        s.parent_mobile = data["parent_mobile"]
                        changed = True
                    if changed:
                        to_update.append(s)
                    updated += 1
                else:
                    new_s = Student(
                        class_name=data["class_name"],
                        section=data["section"],
                        roll_no=data["roll_no"],
                        name=data["name"],
                        parent_mobile=data["parent_mobile"],
                    )
                    to_create.append(new_s)
                    existing_students[key] = new_s
                    created += 1

            with transaction.atomic():
                if to_create:
                    Student.objects.bulk_create(to_create, batch_size=500)
                if to_update:
                    Student.objects.bulk_update(to_update, fields=["name", "parent_mobile"], batch_size=500)

            file_results.append({
                "filename": excel_file.name,
                "class_label": ", ".join(sorted(detected_classes)) or "Unknown",
                "created": created,
                "updated": updated,
                "skipped": skipped,
            })

    return render(request, 'attendance/student_upload.html', {'file_results': file_results})


@login_required
@user_passes_test(is_admin)
def teacher_list(request):
    full_time = Teacher.objects.select_related('user').filter(
        employment_type=Teacher.EMPLOYMENT_FULL
    ).order_by('id')
    part_time = Teacher.objects.select_related('user').filter(
        employment_type=Teacher.EMPLOYMENT_PART
    ).order_by('id')
    return render(request, 'attendance/teacher_list.html', {
        'full_time_teachers': full_time,
        'part_time_teachers': part_time,
        'full_time_count': full_time.count(),
    })


@login_required
@user_passes_test(is_admin)
def teacher_add(request):
    error = None
    employment_type = request.GET.get('type', '').strip() or request.POST.get('employment_type', Teacher.EMPLOYMENT_FULL).strip()
    if employment_type not in (Teacher.EMPLOYMENT_FULL, Teacher.EMPLOYMENT_PART):
        employment_type = Teacher.EMPLOYMENT_FULL

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        name = request.POST.get('name', '').strip()
        mobile = clean_phone_for_storage(request.POST.get('mobile', ''))
        employment_type = request.POST.get('employment_type', Teacher.EMPLOYMENT_FULL).strip()
        if employment_type not in (Teacher.EMPLOYMENT_FULL, Teacher.EMPLOYMENT_PART):
            employment_type = Teacher.EMPLOYMENT_FULL
        assigned_classes_list = request.POST.getlist('assigned_classes')
        assigned_classes = ",".join(c.strip() for c in assigned_classes_list if c.strip())

        if User.objects.filter(username=username).exists():
            error = f"Username '{username}' is already taken."
        else:
            user = User.objects.create_user(username=username, password=password)
            Teacher.objects.create(
                user=user,
                name=name,
                mobile=mobile,
                assigned_classes=assigned_classes,
                employment_type=employment_type,
            )
            return redirect('teacher_list')

    type_label = 'Full-time' if employment_type == Teacher.EMPLOYMENT_FULL else 'Part-time'
    return render(request, 'attendance/teacher_form.html', {
        'mode': 'Add',
        'error': error,
        'class_options': build_choice_options_multi(get_class_choices(), []),
        'employment_type': employment_type,
        'type_label': type_label,
    })


@login_required
@user_passes_test(is_admin)
def teacher_edit(request, teacher_id):
    teacher = get_object_or_404(Teacher, id=teacher_id)
    if request.method == 'POST':
        teacher.name = request.POST.get('name', '').strip()
        teacher.mobile = clean_phone_for_storage(request.POST.get('mobile', ''))
        employment_type = request.POST.get('employment_type', Teacher.EMPLOYMENT_FULL).strip()
        if employment_type not in (Teacher.EMPLOYMENT_FULL, Teacher.EMPLOYMENT_PART):
            employment_type = Teacher.EMPLOYMENT_FULL
        teacher.employment_type = employment_type
        assigned_classes_list = request.POST.getlist('assigned_classes')
        teacher.assigned_classes = ",".join(c.strip() for c in assigned_classes_list if c.strip())
        teacher.save()

        new_password = request.POST.get('password', '').strip()
        if new_password and teacher.user:
            teacher.user.set_password(new_password)
            teacher.user.save()

        return redirect('teacher_list')

    type_label = 'Full-time' if teacher.employment_type == Teacher.EMPLOYMENT_FULL else 'Part-time'
    return render(request, 'attendance/teacher_form.html', {
        'mode': 'Edit',
        'teacher': teacher,
        'class_options': build_choice_options_multi(get_class_choices(), teacher.get_class_list()),
        'employment_type': teacher.employment_type,
        'type_label': type_label,
    })


@login_required
@user_passes_test(is_admin)
def teacher_upload(request):
    file_results = []
    employment_type = request.GET.get('type', request.POST.get('employment_type', Teacher.EMPLOYMENT_FULL)).strip()
    if employment_type not in (Teacher.EMPLOYMENT_FULL, Teacher.EMPLOYMENT_PART):
        employment_type = Teacher.EMPLOYMENT_FULL
    type_label = 'Full-time' if employment_type == Teacher.EMPLOYMENT_FULL else 'Part-time'

    if request.method == 'POST' and request.FILES.getlist('excel_file'):
        employment_type = request.POST.get('employment_type', Teacher.EMPLOYMENT_FULL).strip()
        if employment_type not in (Teacher.EMPLOYMENT_FULL, Teacher.EMPLOYMENT_PART):
            employment_type = Teacher.EMPLOYMENT_FULL
        type_label = 'Full-time' if employment_type == Teacher.EMPLOYMENT_FULL else 'Part-time'

        for excel_file in request.FILES.getlist('excel_file'):
            if not excel_file.name.lower().endswith('.xlsx'):
                file_results.append({
                    "filename": excel_file.name,
                    "error": "Only .xlsx files are allowed.",
                })
                continue

            try:
                wb = openpyxl.load_workbook(excel_file, data_only=True, read_only=True)
                ws = wb.active
                rows = list(ws.iter_rows(values_only=True))
                wb.close()
            except Exception:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "Could not open this file.",
                })
                continue

            if not rows:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "File is empty.",
                })
                continue

            header_error = check_header(rows[0], TEACHER_EXCEL_HEADERS)
            if header_error:
                file_results.append({
                    "filename": excel_file.name,
                    "error": header_error,
                })
                continue

            if len(rows) < 2:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "This file appears to be empty (only a header row, no data rows).",
                })
                continue

            parsed_teachers = {}
            skipped = 0

            for row in rows[1:]:
                if not row or not any(cell is not None and str(cell).strip() != "" for cell in row):
                    continue
                if len(row) < 1:
                    skipped += 1
                    continue

                name = row[0]
                mobile = row[1] if len(row) > 1 else ""
                assigned_class = row[2] if len(row) > 2 else ""

                name_str = str(name).strip() if name is not None else ""
                clean_mobile = clean_phone_for_storage(mobile)

                if not name_str or not clean_mobile:
                    skipped += 1
                    continue

                class_str = str(assigned_class).strip() if assigned_class else ""
                if class_str.endswith('.0'):
                    class_str = class_str[:-2]

                parsed_teachers[clean_mobile] = {
                    "name": name_str,
                    "mobile": clean_mobile,
                    "assigned_classes": class_str,
                }

            if not parsed_teachers:
                file_results.append({
                    "filename": excel_file.name,
                    "error": f"No valid rows found. All {skipped} row(s) were missing a Name or Number value.",
                })
                continue

            mobiles = list(parsed_teachers.keys())
            existing_users = {u.username: u for u in User.objects.filter(username__in=mobiles)}
            existing_teachers = {t.mobile: t for t in Teacher.objects.filter(mobile__in=mobiles).select_related('user')}

            created = 0
            updated = 0
            default_pw = getattr(settings, "DEFAULT_TEACHER_PASSWORD", "")
            if not default_pw:
                file_results.append({
                    "filename": excel_file.name,
                    "error": "DEFAULT_TEACHER_PASSWORD is not configured. Set it in the deployment environment before importing teachers.",
                })
                continue

            with transaction.atomic():
                for mobile, data in parsed_teachers.items():
                    user = existing_users.get(mobile)
                    if not user:
                        user = User.objects.create_user(
                            username=mobile,
                            password=default_pw,
                        )
                        existing_users[mobile] = user

                    teacher = existing_teachers.get(mobile)
                    if teacher:
                        teacher.name = data["name"]
                        teacher.assigned_classes = data["assigned_classes"]
                        teacher.employment_type = employment_type
                        if teacher.user_id != user.id:
                            teacher.user = user
                        teacher.save()
                        updated += 1
                    else:
                        new_t = Teacher.objects.create(
                            name=data["name"],
                            mobile=mobile,
                            assigned_classes=data["assigned_classes"],
                            user=user,
                            employment_type=employment_type,
                        )
                        existing_teachers[mobile] = new_t
                        created += 1

            file_results.append({
                "filename": excel_file.name,
                "created": created,
                "updated": updated,
                "skipped": skipped,
            })

    return render(request, 'attendance/teacher_upload.html', {
        'file_results': file_results,
        'employment_type': employment_type,
        'type_label': type_label,
    })


@login_required
@user_passes_test(is_admin)
def teacher_delete(request, teacher_id):
    teacher = get_object_or_404(Teacher, id=teacher_id)
    if request.method == 'POST':
        linked_user = teacher.user
        teacher.delete()
        if linked_user:
            linked_user.delete()
        return redirect('teacher_list')
    return render(request, 'attendance/teacher_confirm_delete.html', {'teacher': teacher})


@login_required
@user_passes_test(is_admin)
def mark_teacher_attendance(request):
    today = local_today()
    saved = False
    saved_type = None
    sms_queued_count = 0
    sms_warning = None

    if request.method == 'POST':
        section = request.POST.get('section')
        employment_type = Teacher.EMPLOYMENT_FULL if section == 'full' else (
            Teacher.EMPLOYMENT_PART if section == 'part' else None
        )
        if employment_type:
            with transaction.atomic():
                section_teachers = list(Teacher.objects.filter(
                    employment_type=employment_type
                ).order_by('id'))
                existing = {
                    row.teacher_id: row
                    for row in TeacherAttendance.objects.select_for_update().filter(
                        teacher__in=section_teachers, date=today
                    )
                }
                newly_absent_teachers = []
                for teacher in section_teachers:
                    is_present = request.POST.get(f'att_{teacher.id}', 'present') == 'present'
                    previous = existing.get(teacher.id)

                    if previous is None:
                        TeacherAttendance.objects.create(
                            teacher=teacher, date=today, is_present=is_present
                        )
                        if not is_present:
                            newly_absent_teachers.append(teacher)
                    elif previous.is_present != is_present:
                        previous.is_present = is_present
                        previous.save(update_fields=['is_present'])
                        # Queue an alert only for a Present -> Absent change.
                        # Absent -> Present never sends an SMS.
                        if not is_present:
                            newly_absent_teachers.append(teacher)

                if newly_absent_teachers:
                    queued = TeacherAbsenceSms.objects.bulk_create(
                        [
                            TeacherAbsenceSms(teacher=teacher, date=today)
                            for teacher in newly_absent_teachers
                        ],
                        ignore_conflicts=True,
                    )
                    sms_queued_count = len(queued)
                saved, saved_type = True, section

    teachers = Teacher.objects.all().order_by('id')
    attendance_map = {row.teacher_id: row.is_present
                      for row in TeacherAttendance.objects.filter(date=today)}
    teacher_rows = [
        {'teacher': teacher, 'is_present': attendance_map.get(teacher.id, True),
         'is_marked': teacher.id in attendance_map}
        for teacher in teachers
    ]
    full_time_rows = [row for row in teacher_rows if row['teacher'].employment_type == Teacher.EMPLOYMENT_FULL]
    part_time_rows = [row for row in teacher_rows if row['teacher'].employment_type == Teacher.EMPLOYMENT_PART]
    full_already_marked = any(row['is_marked'] for row in full_time_rows)
    part_already_marked = any(row['is_marked'] for row in part_time_rows)
    full_present = sum(1 for row in full_time_rows if row['is_marked'] and row['is_present'])
    full_absent = sum(1 for row in full_time_rows if row['is_marked'] and not row['is_present'])
    part_present = sum(1 for row in part_time_rows if row['is_marked'] and row['is_present'])
    part_absent = sum(1 for row in part_time_rows if row['is_marked'] and not row['is_present'])

    return render(request, 'attendance/mark_teacher_attendance.html', {
        'teachers': teachers, 'teacher_rows': teacher_rows,
        'full_time_rows': full_time_rows, 'part_time_rows': part_time_rows,
        'today': today, 'saved': saved, 'saved_type': saved_type,
        'sms_queued_count': sms_queued_count, 'sms_warning': sms_warning,
        'full_already_marked': full_already_marked, 'part_already_marked': part_already_marked,
        'full_total': len(full_time_rows), 'part_total': len(part_time_rows),
        'full_present': full_present, 'full_absent': full_absent,
        'part_present': part_present, 'part_absent': part_absent,
        'total_teachers': teachers.count(),
    })

@login_required
@user_passes_test(is_admin)
def teacher_attendance_history(request):
    year, month, month_str = _month_bounds(request.GET.get('month'))

    teachers = Teacher.objects.all().order_by('id')
    attendance_counts = {
        row['teacher_id']: {
            'present': row['present'],
            'absent': row['absent'],
        }
        for row in TeacherAttendance.objects.filter(
            date__year=year, date__month=month
        ).values('teacher_id').annotate(
            present=Count('id', filter=Q(is_present=True)),
            absent=Count('id', filter=Q(is_present=False)),
        )
    }
    records = [
        {
            'teacher': teacher,
            'present': attendance_counts.get(teacher.id, {}).get('present', 0),
            'absent': attendance_counts.get(teacher.id, {}).get('absent', 0),
        }
        for teacher in teachers
    ]

    return render(request, 'attendance/teacher_attendance_history.html', {
        'records': records,
        'month_str': month_str,
    })


@login_required
@user_passes_test(is_admin)
def teacher_history_detail(request, teacher_id):
    """Admin-only: one teacher's exact present/absent dates for a month."""
    teacher = get_object_or_404(Teacher, pk=teacher_id)
    year, month, month_str = _month_bounds(request.GET.get('month'))

    records = list(
        TeacherAttendance.objects.filter(teacher=teacher, date__year=year, date__month=month)
        .order_by('date')
    )
    absent_dates = [r.date for r in records if not r.is_present]
    present_dates = [r.date for r in records if r.is_present]

    first_of_month = datetime.date(year, month, 1)
    prev_month = (first_of_month - datetime.timedelta(days=1)).strftime('%Y-%m')
    next_month = f"{year + 1:04d}-01" if month == 12 else f"{year:04d}-{month + 1:02d}"

    return render(request, 'attendance/teacher_history_detail.html', {
        'teacher': teacher,
        'month_str': month_str,
        'prev_month': prev_month,
        'next_month': next_month,
        'present_dates': present_dates,
        'absent_dates': absent_dates,
        'attendance_records': records,
        'present_count': len(present_dates),
        'absent_count': len(absent_dates),
        'total_marked': len(records),
    })


@login_required
@user_passes_test(is_admin)
def correct_teacher_attendance(request, teacher_id):
    """Admin-only: correct one teacher's attendance status for a selected date."""
    if request.method != 'POST':
        return redirect('teacher_history_detail', teacher_id=teacher_id)

    teacher = get_object_or_404(Teacher, pk=teacher_id)
    date_value = parse_date((request.POST.get('date') or '').strip())
    new_status = request.POST.get('status')
    month_value = request.POST.get('month', '')

    if not date_value or new_status not in ('present', 'absent'):
        return redirect('teacher_history_detail', teacher_id=teacher.id)

    TeacherAttendance.objects.update_or_create(
        teacher=teacher,
        date=date_value,
        defaults={'is_present': new_status == 'present'},
    )

    return redirect(
        f"{reverse('teacher_history_detail', args=[teacher.id])}?month={month_value}"
        if month_value else reverse('teacher_history_detail', args=[teacher.id])
    )


@login_required
@user_passes_test(is_admin)
def export_teacher_attendance(request):
    """Date-wise attendance register for all teachers: one column per date
    that has any recorded staff attendance that month, P/A per cell, plus
    Present/Absent totals -- same format as the student month export."""
    year, month, month_str = _month_bounds(request.GET.get('month'))

    teachers = list(Teacher.objects.all().order_by('id'))
    dates = sorted(set(
        TeacherAttendance.objects.filter(
            date__year=year, date__month=month
        ).values_list('date', flat=True)
    ))
    attendance_map = {
        (a.teacher_id, a.date): a.is_present
        for a in TeacherAttendance.objects.filter(date__year=year, date__month=month)
    }

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Teacher Attendance {month_str}"[:31]

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3D32", end_color="1E3D32", fill_type="solid")
    present_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
    absent_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    thin = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin'),
    )

    headers = ["ID", "Name", "Mobile"] + [d.strftime("%d %b") for d in dates] + ["Present", "Absent"]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin

    for row_num, teacher in enumerate(teachers, 2):
        present_count = 0
        absent_count = 0

        ws.cell(row=row_num, column=1, value=teacher.id).border = thin
        name_cell = ws.cell(row=row_num, column=2, value=teacher.name)
        name_cell.border = thin
        name_cell.alignment = Alignment(horizontal="left")
        ws.cell(row=row_num, column=3, value=teacher.mobile or "").border = thin

        col = 4
        for d in dates:
            status_bool = attendance_map.get((teacher.id, d))
            if status_bool is True:
                text, fill = "P", present_fill
                present_count += 1
            elif status_bool is False:
                text, fill = "A", absent_fill
                absent_count += 1
            else:
                text, fill = "-", None

            cell = ws.cell(row=row_num, column=col, value=text)
            cell.border = thin
            cell.alignment = Alignment(horizontal="center")
            if fill:
                cell.fill = fill
            col += 1

        ws.cell(row=row_num, column=col, value=present_count).border = thin
        ws.cell(row=row_num, column=col + 1, value=absent_count).border = thin

    ws.column_dimensions['A'].width = 8
    ws.column_dimensions['B'].width = 28
    ws.column_dimensions['C'].width = 15
    for i in range(len(dates)):
        ws.column_dimensions[openpyxl.utils.get_column_letter(4 + i)].width = 9
    ws.column_dimensions[openpyxl.utils.get_column_letter(4 + len(dates))].width = 10
    ws.column_dimensions[openpyxl.utils.get_column_letter(5 + len(dates))].width = 10
    ws.freeze_panes = "D2"

    filename = f"Teacher_Attendance_{month_str}.xlsx"
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response


@login_required
@user_passes_test(is_admin)
def attendance_history(request):
    class_names = get_class_choices()
    class_filter = request.GET.get('class', '').strip()
    all_classes_selected = class_filter in ('__all__', 'all')
    roll_filter = request.GET.get('roll', '').strip()
    view_mode = 'month' if request.GET.get('view') == 'month' else 'day'

    all_classes = [{'name': c, 'is_selected': (str(c) == class_filter)} for c in class_names]
    class_order = {class_name: index for index, class_name in enumerate(class_names)}

    context = {
        'all_classes': all_classes,
        'class_filter': class_filter,
        'all_classes_selected': all_classes_selected,
        'roll_filter': roll_filter,
        'view_mode': view_mode,
    }

    if view_mode == 'month':
        # Monthly summary needs one specific class (an "all classes" month
        # table would be huge/unreadable) -- same rule as the teacher-facing
        # class_history page.
        year, month, month_str = _month_bounds(request.GET.get('month'))
        records = []
        if class_filter and not all_classes_selected:
            students_qs = Student.objects.filter(class_name=class_filter)
            if roll_filter:
                students_qs = students_qs.filter(roll_no__icontains=roll_filter)
            students = list(students_qs.order_by('section', 'roll_no'))
            month_start = datetime.date(year, month, 1)
            next_month_start = datetime.date(year + (month // 12), (month % 12) + 1, 1)
            monthly_counts = {
                row['student_id']: row
                for row in Attendance.objects.filter(
                    student__in=students,
                    date__gte=month_start,
                    date__lt=next_month_start,
                ).values('student_id').annotate(
                    present=Count('id', filter=Q(is_present=True)),
                    absent=Count('id', filter=Q(is_present=False)),
                )
            }
            for student in students:
                counts = monthly_counts.get(student.id, {})
                present = counts.get('present', 0)
                absent = counts.get('absent', 0)
                records.append({
                    'student': student,
                    'present': present,
                    'absent': absent,
                    'marked_days': present + absent,
                })
        context.update({'month_str': month_str, 'records': records})
        return render(request, 'attendance/attendance_history.html', context)

    date_filter = get_report_date(request.GET.get('date')).isoformat()
    records = []
    if all_classes_selected or class_filter or roll_filter:
        students = Student.objects.all()
        if class_filter and not all_classes_selected:
            students = students.filter(class_name=class_filter)
        if roll_filter:
            students = students.filter(roll_no__icontains=roll_filter)
        students = list(students.order_by('class_name', 'section', 'roll_no'))
        if all_classes_selected:
            students.sort(
                key=lambda student: (
                    class_order.get(student.class_name, len(class_order)),
                    student.section,
                    student.roll_no,
                )
            )

        attendance_map = {
            a.student_id: a.is_present
            for a in Attendance.objects.filter(student__in=students, date=date_filter)
        }
        for student in students:
            status = attendance_map.get(student.id)
            records.append({
                'student': student,
                'status': 'present' if status is True else ('absent' if status is False else 'not_marked'),
            })

    present_count = sum(1 for r in records if r['status'] == 'present')
    absent_count = sum(1 for r in records if r['status'] == 'absent')

    context.update({
        'date_filter': date_filter,
        'records': records,
        'present_count': present_count,
        'absent_count': absent_count,
    })
    return render(request, 'attendance/attendance_history.html', context)

@login_required
@user_passes_test(is_admin)
def export_attendance(request):
    class_filter = request.GET.get('class', '').strip()
    date_filter = get_report_date(request.GET.get('date')).isoformat()

    if not class_filter:
        return redirect('attendance_history')

    students = Student.objects.filter(class_name=class_filter).order_by('roll_no')
    attendance_map = {
        a.student_id: a.is_present
        for a in Attendance.objects.filter(student__class_name=class_filter, date=date_filter)
    }

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Class {class_filter}"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3D32", end_color="1E3D32", fill_type="solid")
    present_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
    absent_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    thin = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )

    headers = ["Roll", "Name", "Class", "Section", "Mobile", "Status"]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin

    for row_num, student in enumerate(students, 2):
        status_bool = attendance_map.get(student.id)
        if status_bool is True:
            status = "Present"
            fill = present_fill
        elif status_bool is False:
            status = "Absent"
            fill = absent_fill
        else:
            status = "Not Marked"
            fill = None

        values = [
            student.roll_no,
            student.name,
            student.class_name,
            student.section,
            student.parent_mobile or "",
            status,
        ]
        for col, val in enumerate(values, 1):
            cell = ws.cell(row=row_num, column=col, value=val)
            cell.border = thin
            cell.alignment = Alignment(horizontal="center" if col != 2 else "left")
            if fill and col == 6:
                cell.fill = fill

    ws.column_dimensions['A'].width = 8
    ws.column_dimensions['B'].width = 28
    ws.column_dimensions['C'].width = 8
    ws.column_dimensions['D'].width = 10
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 12

    filename = f"Attendance_Class_{class_filter}_{date_filter}.xlsx"
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response


@login_required
def export_attendance_month(request):
    """
    Date-wise attendance register for one class/month as an Excel grid:
    one row per student, one column per date that has any attendance
    record that month, each cell showing P/A/- , plus Present/Absent
    totals. Available to admins (any class) and teachers (their own
    assigned class only, enforced the same way as class_history).
    """
    is_admin_user, allowed_classes = _viewer_allowed_classes(request.user)
    class_filter = request.GET.get('class', '').strip()
    if class_filter not in allowed_classes:
        return redirect('dashboard')

    year, month, month_str = _month_bounds(request.GET.get('month'))

    students = list(Student.objects.filter(class_name=class_filter).order_by('section', 'roll_no'))
    dates = sorted(set(
        Attendance.objects.filter(
            student__class_name=class_filter, date__year=year, date__month=month
        ).values_list('date', flat=True)
    ))
    attendance_map = {
        (a.student_id, a.date): a.is_present
        for a in Attendance.objects.filter(student__in=students, date__year=year, date__month=month)
    }

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Class {class_filter} {month_str}"[:31]

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3D32", end_color="1E3D32", fill_type="solid")
    present_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
    absent_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    thin = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin'),
    )

    headers = ["Roll", "Name", "Section"] + [d.strftime("%d %b") for d in dates] + ["Present", "Absent"]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin

    for row_num, student in enumerate(students, 2):
        present_count = 0
        absent_count = 0

        ws.cell(row=row_num, column=1, value=student.roll_no).border = thin
        name_cell = ws.cell(row=row_num, column=2, value=student.name)
        name_cell.border = thin
        name_cell.alignment = Alignment(horizontal="left")
        ws.cell(row=row_num, column=3, value=student.section).border = thin

        col = 4
        for d in dates:
            status_bool = attendance_map.get((student.id, d))
            if status_bool is True:
                text, fill = "P", present_fill
                present_count += 1
            elif status_bool is False:
                text, fill = "A", absent_fill
                absent_count += 1
            else:
                text, fill = "-", None

            cell = ws.cell(row=row_num, column=col, value=text)
            cell.border = thin
            cell.alignment = Alignment(horizontal="center")
            if fill:
                cell.fill = fill
            col += 1

        ws.cell(row=row_num, column=col, value=present_count).border = thin
        ws.cell(row=row_num, column=col + 1, value=absent_count).border = thin

    ws.column_dimensions['A'].width = 8
    ws.column_dimensions['B'].width = 28
    ws.column_dimensions['C'].width = 10
    for i in range(len(dates)):
        ws.column_dimensions[openpyxl.utils.get_column_letter(4 + i)].width = 9
    ws.column_dimensions[openpyxl.utils.get_column_letter(4 + len(dates))].width = 10
    ws.column_dimensions[openpyxl.utils.get_column_letter(5 + len(dates))].width = 10
    ws.freeze_panes = "D2"

    filename = f"Attendance_Class_{class_filter}_{month_str}.xlsx"
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response

@login_required
@user_passes_test(is_admin)
def correct_attendance(request, student_id):
    """Admin-only: fix a wrongly marked attendance record for a given date."""
    if request.method != 'POST':
        return redirect('attendance_history')

    date_str = get_report_date(request.POST.get('date')).isoformat()
    class_filter = request.POST.get('class', '')
    roll_filter = request.POST.get('roll', '')
    new_status = request.POST.get('status')  # 'present' or 'absent'
    send_sms_flag = request.POST.get('send_sms') == 'yes'

    redirect_url = f"{reverse('attendance_history')}?class={class_filter}&roll={roll_filter}&date={date_str}"

    if new_status not in ('present', 'absent'):
        return redirect(redirect_url)

    student = get_object_or_404(Student, id=student_id)
    Attendance.objects.update_or_create(
        student=student,
        date=date_str,
        defaults={'is_present': new_status == 'present'}
    )

    if new_status == 'absent' and send_sms_flag and student.parent_mobile:
        message = build_absent_message(
            student.name,
            date_str,
            roll_no=student.roll_no,
            class_name=f"{student.class_name}{student.section}".strip(),
        )
        send_sms(student.parent_mobile, message)

    return redirect(redirect_url)


@login_required
@user_passes_test(is_admin)
def sms_status(request):
    """Fast SMS delivery status and billing report using database-side aggregates."""
    if request.method == 'POST':
        action = request.POST.get('action')
        kind = request.POST.get('kind')
        message_id = request.POST.get('id')
        model = AbsenceSms if kind == 'student' else (
            TeacherAbsenceSms if kind == 'teacher' else None
        )
        if action == 'retry_all' and model is not None:
            model.objects.filter(status=model.STATUS_FAILED).update(
                status=model.STATUS_PENDING,
                attempts=0,
                next_attempt_at=None,
                last_error='',
            )
        elif action == 'retry' and model is not None:
            model.objects.filter(pk=message_id, status=model.STATUS_FAILED).update(
                status=model.STATUS_PENDING,
                attempts=0,
                next_attempt_at=None,
                last_error='',
            )
        return redirect('sms_status')

    today_local = local_today()
    current_year = today_local.year
    current_month = today_local.month

    try:
        selected_year = int(request.GET.get('year', current_year))
        if selected_year < 2000 or selected_year > current_year + 1:
            raise ValueError
    except (ValueError, TypeError):
        selected_year = current_year

    raw_months = request.GET.getlist('months')
    all_months = request.GET.get('all_months') == '1'
    show_monthly_billing = bool(raw_months) or all_months
    selected_months = []
    if all_months:
        selected_months = list(range(1, 13))
    else:
        for value in raw_months:
            try:
                month_value = int(value)
                if 1 <= month_value <= 12 and month_value not in selected_months:
                    selected_months.append(month_value)
            except (ValueError, TypeError):
                continue
        if not selected_months:
            if selected_year == current_year:
                selected_months = [current_month]
            else:
                selected_months = list(range(1, 13))
                all_months = True
    selected_months.sort()

    month_names = [
        'January', 'February', 'March', 'April', 'May', 'June',
        'July', 'August', 'September', 'October', 'November', 'December',
    ]

    # Billing aggregates change only when SMS delivery records change. Cache
    # these read-heavy summaries briefly so opening/reloading this page does not
    # repeatedly scan the complete SMS history. Queue lists and retry actions
    # remain live; the billing cards refresh automatically within 15 seconds.
    def sent_month_map(model, year_value, status_value=None):
        cache_key = f"sms_status:monthly:{model._meta.label_lower}:{year_value}:{status_value or 'all'}"

        def calculate():
            year_start = timezone.make_aware(datetime.datetime(year_value, 1, 1))
            next_year_start = timezone.make_aware(datetime.datetime(year_value + 1, 1, 1))
            qs = model.objects.filter(
                sent_at__gte=year_start,
                sent_at__lt=next_year_start,
            )
            if status_value is not None:
                qs = qs.filter(status=status_value)
            return {
                row['sent_at__month']: {
                    'total': row['total'] or 0,
                    'segments': row['segments'] or 0,
                }
                for row in qs.values('sent_at__month').annotate(
                    total=Count('pk'),
                    segments=Sum('sms_segments'),
                )
            }

        return cache.get_or_set(cache_key, calculate, timeout=15)

    def all_time_totals(model, status_value=None):
        cache_key = f"sms_status:all_time:{model._meta.label_lower}:{status_value or 'all'}"

        def calculate():
            qs = model.objects.filter(sent_at__isnull=False)
            if status_value is not None:
                qs = qs.filter(status=status_value)
            result = qs.aggregate(total=Count('pk'), segments=Sum('sms_segments'))
            return {'total': result['total'] or 0, 'segments': result['segments'] or 0}

        return cache.get_or_set(cache_key, calculate, timeout=15)

    def totals_for_months(student_map, teacher_map, emergency_map, months):
        student = {
            'total': sum(student_map.get(m, {}).get('total', 0) for m in months),
            'segments': sum(student_map.get(m, {}).get('segments', 0) for m in months),
        }
        teacher = {
            'total': sum(teacher_map.get(m, {}).get('total', 0) for m in months),
            'segments': sum(teacher_map.get(m, {}).get('segments', 0) for m in months),
        }
        emergency = {
            'total': sum(emergency_map.get(m, {}).get('total', 0) for m in months),
            'segments': sum(emergency_map.get(m, {}).get('segments', 0) for m in months),
        }
        return {
            'student': student['total'],
            'teacher': teacher['total'],
            'emergency': emergency['total'],
            'total': student['total'] + teacher['total'] + emergency['total'],
            'segments': student['segments'] + teacher['segments'] + emergency['segments'],
            'student_segments': student['segments'],
            'teacher_segments': teacher['segments'],
            'emergency_segments': emergency['segments'],
        }

    student_all = all_time_totals(AbsenceSms, AbsenceSms.STATUS_SENT)
    teacher_all = all_time_totals(TeacherAbsenceSms, TeacherAbsenceSms.STATUS_SENT)
    emergency_all = all_time_totals(EmergencySmsLog)
    all_time_total_sent = student_all['total'] + teacher_all['total'] + emergency_all['total']
    all_time_segments = student_all['segments'] + teacher_all['segments'] + emergency_all['segments']

    current_student_map = sent_month_map(AbsenceSms, current_year, AbsenceSms.STATUS_SENT)
    current_teacher_map = sent_month_map(TeacherAbsenceSms, current_year, TeacherAbsenceSms.STATUS_SENT)
    current_emergency_map = sent_month_map(EmergencySmsLog, current_year)
    current_month_totals = totals_for_months(
        current_student_map, current_teacher_map, current_emergency_map, [current_month]
    )

    if selected_year == current_year:
        student_map, teacher_map, emergency_map = (
            current_student_map, current_teacher_map, current_emergency_map
        )
    else:
        student_map = sent_month_map(AbsenceSms, selected_year, AbsenceSms.STATUS_SENT)
        teacher_map = sent_month_map(TeacherAbsenceSms, selected_year, TeacherAbsenceSms.STATUS_SENT)
        emergency_map = sent_month_map(EmergencySmsLog, selected_year)

    selected_totals = totals_for_months(student_map, teacher_map, emergency_map, selected_months)
    monthly_rows = []
    for month_number, month_label in enumerate(month_names, start=1):
        month_total = totals_for_months(
            student_map, teacher_map, emergency_map, [month_number]
        )
        monthly_rows.append({
            'number': month_number,
            'label': month_label,
            'total': month_total['total'],
            'student': month_total['student'],
            'teacher': month_total['teacher'],
            'emergency': month_total['emergency'],
            'student_segments': month_total['student_segments'],
            'teacher_segments': month_total['teacher_segments'],
            'emergency_segments': month_total['emergency_segments'],
            'segments': month_total['segments'],
            'billable_total': month_total['segments'],
            'selected': month_number in selected_months,
        })

    selected_month_labels = ', '.join(month_names[m - 1] for m in selected_months)
    year_options = list(range(max(2020, current_year - 5), current_year + 2))

    def queue_counts(model):
        # One indexed aggregate query per SMS type instead of separate COUNT
        # queries for failed and pending queues.
        month_ranges = Q()
        for month_value in selected_months:
            month_start = timezone.make_aware(
                datetime.datetime(selected_year, month_value, 1)
            )
            if month_value == 12:
                month_end = timezone.make_aware(
                    datetime.datetime(selected_year + 1, 1, 1)
                )
            else:
                month_end = timezone.make_aware(
                    datetime.datetime(selected_year, month_value + 1, 1)
                )
            month_ranges |= Q(created_at__gte=month_start, created_at__lt=month_end)

        result = model.objects.filter(
            month_ranges,
            status__in=[model.STATUS_FAILED, model.STATUS_PENDING],
        ).aggregate(
            failed=Count('pk', filter=Q(status=model.STATUS_FAILED)),
            pending=Count('pk', filter=Q(status=model.STATUS_PENDING)),
        )
        return {'failed': result['failed'] or 0, 'pending': result['pending'] or 0}

    student_queue = queue_counts(AbsenceSms)
    teacher_queue = queue_counts(TeacherAbsenceSms)
    counts = {
        'student': {
            'sent': selected_totals['student'],
            'failed': student_queue['failed'],
            'pending': student_queue['pending'],
            'segments': selected_totals['student_segments'],
        },
        'teacher': {
            'sent': selected_totals['teacher'],
            'failed': teacher_queue['failed'],
            'pending': teacher_queue['pending'],
            'segments': selected_totals['teacher_segments'],
        },
    }

    # Only fetch the newest 50 failed/pending records per category.
    student_failed = (
        AbsenceSms.objects.select_related('student')
        .filter(status=AbsenceSms.STATUS_FAILED)
        .order_by('-created_at')[:50]
    )
    student_pending = (
        AbsenceSms.objects.select_related('student')
        .filter(status=AbsenceSms.STATUS_PENDING)
        .order_by('-created_at')[:50]
    )
    teacher_failed = (
        TeacherAbsenceSms.objects.select_related('teacher')
        .filter(status=TeacherAbsenceSms.STATUS_FAILED)
        .order_by('-created_at')[:50]
    )
    teacher_pending = (
        TeacherAbsenceSms.objects.select_related('teacher')
        .filter(status=TeacherAbsenceSms.STATUS_PENDING)
        .order_by('-created_at')[:50]
    )

    return render(request, 'attendance/sms_status.html', {
        'student_failed': student_failed,
        'student_pending': student_pending,
        'teacher_failed': teacher_failed,
        'teacher_pending': teacher_pending,
        'counts': counts,
        'current_year': current_year,
        'current_month': current_month,
        'current_month_label': month_names[current_month - 1],
        'current_month_totals': current_month_totals,
        'all_time_total_sent': all_time_total_sent,
        'all_time_student_sent': student_all['total'],
        'all_time_teacher_sent': teacher_all['total'],
        'all_time_emergency_sent': emergency_all['total'],
        'all_time_segments': all_time_segments,
        'selected_year': selected_year,
        'selected_months': selected_months,
        'selected_month_labels': selected_month_labels,
        'selected_totals': selected_totals,
        'monthly_rows': monthly_rows,
        'year_options': year_options,
        'all_months': all_months,
        'show_monthly_billing': show_monthly_billing,
    })



def _viewer_allowed_classes(user):
    """
    Returns (is_admin_user, [class_names_this_user_may_view]).
    Admins may view every class; a teacher may only view the class(es)
    assigned to them. Used by the read-only class/student history report
    below so a teacher can check their own class's attendance history
    (day-by-day, monthly summary, or one student's absent dates) without
    getting admin-level access to every class or to correction actions.
    """
    if is_admin(user):
        return True, get_class_choices()
    teacher = Teacher.objects.filter(user=user).first()
    if not teacher:
        return False, []
    allowed = [c for c in teacher.get_class_list() if c in get_class_choices()]
    return False, allowed


def _month_bounds(month_str):
    """Parse a 'YYYY-MM' string, falling back to the current local month."""
    try:
        year, month = map(int, (month_str or '').split('-'))
        datetime.date(year, month, 1)  # validates month is 1-12
    except (ValueError, TypeError):
        today_local = local_today()
        year, month = today_local.year, today_local.month
    return year, month, f"{year:04d}-{month:02d}"


@login_required
def class_history(request):
    """
    Read-only attendance report for teachers (their own class) and admins
    (any class). Two modes:
      - Day view (default): who was present/absent/not-marked on one date.
      - Month view: present/absent totals per student for a whole month,
        each linking to that student's day-by-day detail.
    """
    is_admin_user, allowed_classes = _viewer_allowed_classes(request.user)
    if not allowed_classes:
        return render(request, 'attendance/class_history.html', {'no_access': True})

    class_filter = request.GET.get('class', '').strip()
    if class_filter not in allowed_classes:
        class_filter = allowed_classes[0]

    view_mode = 'month' if request.GET.get('view') == 'month' else 'day'
    roll_filter = request.GET.get('roll', '').strip()

    students_qs = Student.objects.filter(class_name=class_filter)
    if roll_filter:
        students_qs = students_qs.filter(roll_no__icontains=roll_filter)
    students = list(students_qs.order_by('section', 'roll_no'))

    context = {
        'is_admin_user': is_admin_user,
        'allowed_classes': allowed_classes,
        'class_filter': class_filter,
        'view_mode': view_mode,
        'roll_filter': roll_filter,
    }

    if view_mode == 'month':
        year, month, month_str = _month_bounds(request.GET.get('month'))
        month_start = datetime.date(year, month, 1)
        next_month_start = datetime.date(year + (month // 12), (month % 12) + 1, 1)
        monthly_counts = {
            row['student_id']: row
            for row in Attendance.objects.filter(
                student__in=students,
                date__gte=month_start,
                date__lt=next_month_start,
            ).values('student_id').annotate(
                present=Count('id', filter=Q(is_present=True)),
                absent=Count('id', filter=Q(is_present=False)),
            )
        }
        records = []
        for student in students:
            counts = monthly_counts.get(student.id, {})
            present = counts.get('present', 0)
            absent = counts.get('absent', 0)
            records.append({
                'student': student,
                'present': present,
                'absent': absent,
                'marked_days': present + absent,
            })
        context.update({'month_str': month_str, 'records': records})
    else:
        date_filter = get_report_date(request.GET.get('date')).isoformat()
        attendance_map = {
            a.student_id: a.is_present
            for a in Attendance.objects.filter(student__in=students, date=date_filter)
        }
        records = []
        for student in students:
            status = attendance_map.get(student.id)
            records.append({
                'student': student,
                'status': 'present' if status is True else ('absent' if status is False else 'not_marked'),
            })
        context.update({
            'date_filter': date_filter,
            'records': records,
            'present_count': sum(1 for r in records if r['status'] == 'present'),
            'absent_count': sum(1 for r in records if r['status'] == 'absent'),
        })

    return render(request, 'attendance/class_history.html', context)


@login_required
def student_history_detail(request, student_id):
    """
    One student's full attendance for a chosen month: which dates they
    were present/absent, with prev/next month navigation. Accessible to
    admins for any student, and to a teacher only for a student in one
    of their own assigned classes.
    """
    student = get_object_or_404(Student, pk=student_id)
    is_admin_user, allowed_classes = _viewer_allowed_classes(request.user)
    if not is_admin_user and student.class_name not in allowed_classes:
        return render(request, 'attendance/class_history.html', {'no_access': True})

    year, month, month_str = _month_bounds(request.GET.get('month'))

    records = list(
        Attendance.objects.filter(student=student, date__year=year, date__month=month)
        .order_by('date')
    )
    absent_dates = [r.date for r in records if not r.is_present]
    present_dates = [r.date for r in records if r.is_present]

    first_of_month = datetime.date(year, month, 1)
    prev_month = (first_of_month - datetime.timedelta(days=1)).strftime('%Y-%m')
    next_month = f"{year + 1:04d}-01" if month == 12 else f"{year:04d}-{month + 1:02d}"

    return render(request, 'attendance/student_history_detail.html', {
        'student': student,
        'is_admin_user': is_admin_user,
        'month_str': month_str,
        'prev_month': prev_month,
        'next_month': next_month,
        'present_dates': present_dates,
        'absent_dates': absent_dates,
        'present_count': len(present_dates),
        'absent_count': len(absent_dates),
        'total_marked': len(records),
    })


@login_required
def absent_report(request):
    """
    Quick "who was absent on a given day" list for a teacher's own class
    (or any class, for an admin) -- defaults to yesterday, with prev/next
    day navigation. This is the fast, no-filters-needed view a teacher
    opens right after logging in; the full history/correction tools
    live on the separate history pages.
    """
    is_admin_user, allowed_classes = _viewer_allowed_classes(request.user)
    if not allowed_classes:
        return render(request, 'attendance/absent_report.html', {'no_access': True})

    class_filter = request.GET.get('class', '').strip()
    if class_filter not in allowed_classes:
        class_filter = allowed_classes[0]

    date_param = request.GET.get('date', '').strip()
    if date_param:
        target_date = get_report_date(date_param)
    else:
        target_date = local_today() - datetime.timedelta(days=1)

    total_students = Student.objects.filter(class_name=class_filter).count()
    marked_count = Attendance.objects.filter(
        student__class_name=class_filter, date=target_date
    ).count()
    absentees = list(
        Attendance.objects.select_related('student')
        .filter(student__class_name=class_filter, date=target_date, is_present=False)
        .order_by('student__section', 'student__roll_no')
    )

    return render(request, 'attendance/absent_report.html', {
        'is_admin_user': is_admin_user,
        'allowed_classes': allowed_classes,
        'class_filter': class_filter,
        'target_date': target_date,
        'prev_date': (target_date - datetime.timedelta(days=1)).isoformat(),
        'next_date': (target_date + datetime.timedelta(days=1)).isoformat(),
        'is_today': target_date == local_today(),
        'absentees': absentees,
        'absent_count': len(absentees),
        'total_students': total_students,
        'marked_count': marked_count,
        'was_taken': marked_count > 0,
        'is_complete': total_students > 0 and marked_count == total_students,
    })
