from django.db import transaction
from uuid import UUID
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.profile_permissions import is_super_admin_account
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from apps.academics.models import TermStudentRegistration
from apps.examinations.models import (
    ScoreCorrectionRequest,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from .models import Student, StudentEnrollment, StudentEnrollmentErasureJob


ERASURE_CHUNK_SIZE = 3


def _require_super_admin(user):
    if not is_super_admin_account(user):
        raise PermissionDenied('Only SUPER_ADMIN can erase student session enrollments.')


def erasure_job_data(job):
    total = job.total_enrollments or 0
    processed = job.processed_enrollments or 0
    return {
        'job_id': str(job.pk),
        'student_id': str(job.student_id),
        'student_name': f'{job.student.first_name} {job.student.last_name}'.strip(),
        'status': job.status,
        'reason': job.reason,
        'total_enrollments': total,
        'processed_enrollments': processed,
        'remaining_enrollments': max(total - processed, 0),
        'progress_percent': round(processed / total * 100, 1) if total else 100,
        'chunk_size': ERASURE_CHUNK_SIZE,
        'enrollments': job.enrollment_snapshot,
        'removed_record_counts': job.removed_record_counts or {},
        'failure_message': job.failure_message or '',
        'failure_offset': job.failure_offset,
        'created_at': job.created_at.isoformat() if job.created_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'completed_at': job.completed_at.isoformat() if job.completed_at else None,
    }


class StudentEnrollmentErasureJobsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, student_id):
        _require_super_admin(request.user)
        student = get_object_or_404(Student, pk=student_id)
        jobs = StudentEnrollmentErasureJob.objects.filter(student=student).select_related('student')[:10]
        return Response({'success': True, 'results': [erasure_job_data(job) for job in jobs]})

    def post(self, request, student_id):
        _require_super_admin(request.user)
        raw_ids = request.data.get('academic_session_ids')
        reason = str(request.data.get('reason') or '').strip()
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValidationError({'academic_session_ids': 'Select at least one academic session.'})
        try:
            session_ids = [str(UUID(str(value))) for value in raw_ids]
        except (TypeError, ValueError, AttributeError):
            raise ValidationError({'academic_session_ids': 'One or more academic session IDs are invalid.'})
        if len(session_ids) != len(set(session_ids)):
            raise ValidationError({'academic_session_ids': 'Duplicate academic sessions were supplied.'})
        if len(reason) < 5:
            raise ValidationError({'reason': 'Provide a deletion reason of at least 5 characters.'})
        if len(reason) > 2000:
            raise ValidationError({'reason': 'The reason cannot exceed 2,000 characters.'})

        with transaction.atomic():
            student = get_object_or_404(Student.objects.select_for_update(of=('self',)).select_related('user'), pk=student_id)
            enrollments = list(
                StudentEnrollment.objects.filter(
                    student=student,
                    academic_session_id__in=session_ids,
                ).select_related('academic_session', 'class_obj', 'class_arm').order_by('academic_session__start_date')
            )
            if len(enrollments) != len(session_ids):
                raise ValidationError({'academic_session_ids': 'One or more selected sessions do not have an enrollment for this student.'})

            active_job = StudentEnrollmentErasureJob.objects.filter(
                student=student,
                status__in=[StudentEnrollmentErasureJob.Status.QUEUED, StudentEnrollmentErasureJob.Status.PROCESSING, StudentEnrollmentErasureJob.Status.FAILED],
            ).first()
            if active_job:
                return Response({
                    'success': False,
                    'code': 'ENROLLMENT_ERASURE_JOB_EXISTS',
                    'message': 'An unfinished enrollment-erasure job already exists for this student. Resume or complete it before creating another.',
                    'data': erasure_job_data(active_job),
                }, status=status.HTTP_409_CONFLICT)

            snapshot = [
                {
                    'enrollment_id': str(item.pk),
                    'academic_session_id': str(item.academic_session_id),
                    'academic_session': item.academic_session.name,
                    'class_name': item.class_obj.name if item.class_obj_id else None,
                    'class_arm': item.class_arm.name if item.class_arm_id else None,
                    'enrollment_status': item.status,
                }
                for item in enrollments
            ]
            job = StudentEnrollmentErasureJob.objects.create(
                student=student,
                enrollment_snapshot=snapshot,
                enrollment_ids=[str(item.pk) for item in enrollments],
                total_enrollments=len(enrollments),
                processed_enrollments=0,
                chunk_size=ERASURE_CHUNK_SIZE,
                status=StudentEnrollmentErasureJob.Status.QUEUED,
                reason=reason,
                created_by=request.user,
                removed_record_counts={},
            )
            log_audit_event(
                action=AuditAction.DELETE,
                category=AuditCategory.STUDENTS,
                description='SUPER_ADMIN initiated permanent academic-session enrollment erasure.',
                actor=request.user,
                affected_object=job,
                metadata={
                    'student_id': str(student.pk),
                    'student_login_id': student.user.login_id,
                    'selected_enrollments': snapshot,
                    'reason': reason,
                    'job_id': str(job.pk),
                },
            )
            return Response({
                'success': True,
                'message': f'Erasure job created for {len(enrollments)} academic-session enrollment(s).',
                'data': erasure_job_data(job),
            }, status=status.HTTP_201_CREATED)


class StudentEnrollmentErasureJobStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, job_id):
        _require_super_admin(request.user)
        job = get_object_or_404(StudentEnrollmentErasureJob.objects.select_related('student'), pk=job_id)
        return Response({'success': True, 'data': erasure_job_data(job)})


class StudentEnrollmentErasureJobProcessNextView(APIView):
    """Delete at most three selected enrollment records in one committed request."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, job_id):
        _require_super_admin(request.user)
        try:
            with transaction.atomic():
                job = StudentEnrollmentErasureJob.objects.select_for_update(of=('self',)).select_related('student').get(pk=job_id)
                if job.status == StudentEnrollmentErasureJob.Status.COMPLETED:
                    return Response({'success': True, 'message': 'Enrollment erasure is already complete.', 'data': erasure_job_data(job)})

                offset = job.processed_enrollments
                batch_ids = job.enrollment_ids[offset:offset + ERASURE_CHUNK_SIZE]
                if not batch_ids:
                    job.status = StudentEnrollmentErasureJob.Status.COMPLETED
                    job.completed_at = job.completed_at or timezone.now()
                    job.failure_message = ''
                    job.save(update_fields=['status', 'completed_at', 'failure_message', 'updated_at'])
                    return Response({'success': True, 'data': erasure_job_data(job)})

                job.status = StudentEnrollmentErasureJob.Status.PROCESSING
                job.started_at = job.started_at or timezone.now()
                job.failure_offset = offset
                job.failure_message = ''
                job.save(update_fields=['status', 'started_at', 'failure_offset', 'failure_message', 'updated_at'])

                counts = dict(job.removed_record_counts or {})
                for enrollment_id in batch_ids:
                    enrollment = StudentEnrollment.objects.select_for_update().get(
                        pk=enrollment_id, student_id=job.student_id,
                    )
                    # Remove protected descendants explicitly before deleting the enrollment.
                    score_ids = list(StudentScore.objects.filter(student_enrollment=enrollment).values_list('pk', flat=True))
                    correction_count, _ = ScoreCorrectionRequest.objects.filter(student_score_id__in=score_ids).delete()
                    score_count, _ = StudentScore.objects.filter(student_enrollment=enrollment).delete()
                    result_count, _ = StudentResult.objects.filter(student_enrollment=enrollment).delete()
                    summary_count, _ = StudentTermSummary.objects.filter(student_enrollment=enrollment).delete()
                    registration_count, _ = TermStudentRegistration.objects.filter(student_enrollment=enrollment).delete()
                    enrollment_id_snapshot = str(enrollment.pk)
                    _deleted, detail = enrollment.delete()  # cascades session and staged subject registrations

                    increments = {
                        'score_correction_requests': correction_count,
                        'assessment_scores': score_count,
                        'subject_results': result_count,
                        'term_summaries': summary_count,
                        'term_subject_registrations': registration_count,
                        'enrollment_cascade_records': max(sum(detail.values()) - 1, 0),
                    }
                    for key, value in increments.items():
                        counts[key] = int(counts.get(key, 0)) + int(value)
                    counts['enrollments'] = int(counts.get('enrollments', 0)) + 1
                    counts.setdefault('deleted_enrollment_ids', []).append(enrollment_id_snapshot)

                job.processed_enrollments = min(offset + len(batch_ids), job.total_enrollments)
                job.removed_record_counts = counts
                just_completed = job.processed_enrollments >= job.total_enrollments
                if just_completed:
                    job.status = StudentEnrollmentErasureJob.Status.COMPLETED
                    job.completed_at = timezone.now()
                else:
                    job.status = StudentEnrollmentErasureJob.Status.PROCESSING
                job.failure_message = ''
                job.save(update_fields=[
                    'processed_enrollments', 'removed_record_counts', 'status',
                    'completed_at', 'failure_message', 'updated_at',
                ])
                if just_completed:
                    log_audit_event(
                        action=AuditAction.DELETE,
                        category=AuditCategory.STUDENTS,
                        description='SUPER_ADMIN completed permanent academic-session enrollment erasure.',
                        actor=request.user,
                        affected_object=job,
                        metadata={
                            'student_id': str(job.student_id),
                            'job_id': str(job.pk),
                            'removed_record_counts': counts,
                            'reason': job.reason,
                        },
                    )
                data = erasure_job_data(job)
            return Response({
                'success': True,
                'message': 'Enrollment erasure completed.' if data['status'] == StudentEnrollmentErasureJob.Status.COMPLETED else 'Enrollment batch processed.',
                'data': data,
            })
        except StudentEnrollmentErasureJob.DoesNotExist:
            return Response({'success': False, 'message': 'The erasure job could not be found.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            # The failed batch transaction has rolled back; preserve the last successful offset.
            with transaction.atomic():
                job = StudentEnrollmentErasureJob.objects.select_for_update().filter(pk=job_id).first()
                if job and job.status != StudentEnrollmentErasureJob.Status.COMPLETED:
                    job.status = StudentEnrollmentErasureJob.Status.FAILED
                    job.failure_offset = job.processed_enrollments
                    job.failure_message = str(exc)[:2000]
                    job.save(update_fields=['status', 'failure_offset', 'failure_message', 'updated_at'])
            return Response({
                'success': False,
                'message': 'This enrollment batch could not be completed. No partial changes from the failed batch were committed. You can safely resume the job.',
                'error': str(exc)[:500],
            }, status=status.HTTP_409_CONFLICT)
