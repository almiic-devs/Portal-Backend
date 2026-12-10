from datetime import timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.academics.models import AcademicSession
from apps.examinations.models import Examination
from apps.students.models import StudentEnrollment
from apps.students.models import StudentGuardian
from apps.staff.models import TeacherAssignment
from apps.communications.models import NotificationCategory
from apps.communications.services import notify_users


class Command(BaseCommand):
    help = 'Dispatch idempotent web-push and in-app reminders for upcoming academic sessions and examinations.'

    def _recipients(self, enrollments):
        enrollments = list(enrollments.select_related('student__user'))
        student_ids = list({str(row.student.user_id) for row in enrollments if row.student.user_id})
        guardian_ids = list({str(value) for value in StudentGuardian.objects.filter(
            student_id__in=[row.student_id for row in enrollments],
            receives_notifications=True,
            guardian__is_active=True,
        ).values_list('guardian_id', flat=True)})
        return student_ids, guardian_ids

    def _staff_user_ids(self, session, class_ids=None):
        qs = TeacherAssignment.objects.filter(academic_session=session, is_active=True)
        if class_ids:
            qs = qs.filter(class_obj_id__in=class_ids)
        return list({str(value) for value in qs.values_list('staff__user_id', flat=True) if value})

    def handle(self, *args, **options):
        today = timezone.localdate()
        session_offsets = {7: 'SESSION_START_7D', 1: 'SESSION_START_1D', 0: 'SESSION_START_TODAY'}
        exam_offsets = {1: 'EXAM_START_1D', 0: 'EXAM_START_TODAY'}
        total = 0

        for offset, event_type in session_offsets.items():
            target_date = today + timedelta(days=offset)
            for session in AcademicSession.objects.filter(start_date=target_date):
                enrollments = StudentEnrollment.objects.filter(
                    academic_session=session,
                    status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                )
                student_ids, guardian_ids = self._recipients(enrollments)
                if student_ids or guardian_ids:
                    phrase = 'starts today' if offset == 0 else 'starts tomorrow' if offset == 1 else f'starts in {offset} days'
                    notice_message = f'The {session.name} academic session {phrase}. Please check the school calendar for details.'
                    total += notify_users(
                        student_ids, event_type=event_type, category=NotificationCategory.ACADEMIC,
                        title='Academic session reminder', message=notice_message,
                        target_url='/student/dashboard', idempotency_prefix=f'{event_type}:{session.pk}:{target_date.isoformat()}:STUDENT',
                        payload={'academic_session_id': str(session.pk)},
                    )
                    total += notify_users(
                        guardian_ids, event_type=event_type, category=NotificationCategory.ACADEMIC,
                        title='Academic session reminder', message=notice_message,
                        target_url='/parent/dashboard', idempotency_prefix=f'{event_type}:{session.pk}:{target_date.isoformat()}:PARENT',
                        payload={'academic_session_id': str(session.pk)},
                    )
                    total += notify_users(
                        self._staff_user_ids(session), event_type=event_type, category=NotificationCategory.ACADEMIC,
                        title='Academic session reminder', message=notice_message,
                        target_url='/staff/dashboard', idempotency_prefix=f'{event_type}:{session.pk}:{target_date.isoformat()}:STAFF',
                        payload={'academic_session_id': str(session.pk)},
                    )

        for offset, event_type in exam_offsets.items():
            target_date = today + timedelta(days=offset)
            for exam in Examination.objects.select_related('academic_session', 'academic_term').filter(
                start_date=target_date, is_active=True,
            ).filter(status__in=[Examination.ExamStatus.SCHEDULED, Examination.ExamStatus.ONGOING]):
                enrollments = StudentEnrollment.objects.filter(
                    academic_session=exam.academic_session,
                    status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                )
                applicable = list(exam.applicable_classes.values_list('id', flat=True))
                if applicable:
                    enrollments = enrollments.filter(class_obj_id__in=applicable)
                student_ids, guardian_ids = self._recipients(enrollments)
                if student_ids or guardian_ids:
                    phrase = 'starts today' if offset == 0 else 'starts tomorrow'
                    notice_message = f'{exam.name} {phrase}. Please review the examination timetable and instructions.'
                    payload = {'examination_id': str(exam.pk), 'academic_term_id': str(exam.academic_term_id)}
                    total += notify_users(
                        student_ids, event_type=event_type, category=NotificationCategory.EXAMINATIONS,
                        title='Examination reminder', message=notice_message,
                        target_url='/student/examinations', idempotency_prefix=f'{event_type}:{exam.pk}:{target_date.isoformat()}:STUDENT', payload=payload,
                    )
                    total += notify_users(
                        guardian_ids, event_type=event_type, category=NotificationCategory.EXAMINATIONS,
                        title='Examination reminder', message=notice_message,
                        target_url='/parent/examinations', idempotency_prefix=f'{event_type}:{exam.pk}:{target_date.isoformat()}:PARENT', payload=payload,
                    )
                    total += notify_users(
                        self._staff_user_ids(exam.academic_session, applicable or None),
                        event_type=event_type, category=NotificationCategory.EXAMINATIONS,
                        title='Examination reminder', message=notice_message,
                        target_url='/staff/examinations', idempotency_prefix=f'{event_type}:{exam.pk}:{target_date.isoformat()}:STAFF', payload=payload,
                    )

        self.stdout.write(self.style.SUCCESS(f'Created {total} in-app notification(s); push delivery was attempted for subscribed devices.'))
