from uuid import UUID
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import is_super_admin_account
from .models import Student, StudentPromotionJob, StudentPromotionLog
from .serializers import StudentPromotionSerializer
from .services import promote_students_service


DEFAULT_PROMOTION_CHUNK_SIZE = 10
MAX_PROMOTION_CHUNK_SIZE = 25


def promotion_job_data(job):
    """Return a compact, stable progress representation for the frontend."""
    total = job.total_students or 0
    processed = job.processed_students or 0
    percent = round((processed / total) * 100, 1) if total else 100
    return {
        'job_id': str(job.pk),
        'log_id': str(job.promotion_log_id),
        'status': job.status,
        'total_students': total,
        'processed_students': processed,
        'remaining_students': max(total - processed, 0),
        'promoted_count': job.promotion_log.promoted_students_count,
        'progress_percent': percent,
        'chunk_size': job.chunk_size,
        'failure_message': job.failure_message or '',
        'failure_offset': job.failure_offset,
        'source_session': job.source_session.name,
        'destination_session': job.destination_session.name,
        'source_class': job.source_class.name if job.source_class_id else None,
        'destination_class': job.destination_class.name,
        'destination_track_counts': {
            track: list((job.destination_track_mapping or {}).values()).count(track)
            for track in sorted(set((job.destination_track_mapping or {}).values()))
        },
        'created_at': job.created_at.isoformat() if job.created_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'completed_at': job.completed_at.isoformat() if job.completed_at else None,
    }


def promotion_job_queryset():
    return StudentPromotionJob.objects.select_related(
        'source_session', 'source_class', 'destination_session',
        'destination_class', 'promotion_log', 'created_by',
    )


class StudentPromotionJobListCreateView(APIView):
    """Create a staged promotion job or list recent jobs for administrators."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        jobs = promotion_job_queryset().order_by('-created_at')[:30]
        return Response({
            'success': True,
            'results': [promotion_job_data(job) for job in jobs],
        })

    def post(self, request):
        serializer = StudentPromotionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                'success': False,
                'message': 'Student promotion validation failed.',
                'errors': serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        validated = serializer.validated_data
        selected_students = validated['student_ids']
        student_ids = [str(student.pk if isinstance(student, Student) else student) for student in selected_students]

        # Preserve the existing account hierarchy rule for the complete job.
        if not is_super_admin_account(request.user):
            protected_login_ids = list(
                Student.objects.filter(
                    pk__in=student_ids,
                    user__roles__name='SUPER_ADMIN',
                ).values_list('user__login_id', flat=True)
            )
            if protected_login_ids:
                return Response({
                    'success': False,
                    'message': (
                        'An ADMIN account cannot promote a SUPER_ADMIN student profile: '
                        + ', '.join(protected_login_ids)
                    ),
                }, status=status.HTTP_403_FORBIDDEN)

        try:
            chunk_size = int(request.data.get('chunk_size') or DEFAULT_PROMOTION_CHUNK_SIZE)
        except (TypeError, ValueError):
            chunk_size = DEFAULT_PROMOTION_CHUNK_SIZE
        if chunk_size < 1 or chunk_size > MAX_PROMOTION_CHUNK_SIZE:
            return Response({
                'success': False,
                'message': f'Promotion chunk size must be between 1 and {MAX_PROMOTION_CHUNK_SIZE}.',
            }, status=status.HTTP_400_BAD_REQUEST)

        destination_arm_mapping = {
            str(source_key): str(target_arm.pk if hasattr(target_arm, 'pk') else target_arm)
            for source_key, target_arm in (validated.get('destination_arm_mapping') or {}).items()
        }
        destination_arm = validated.get('destination_class_arm')
        destination_track_mapping = {
            str(student_id): track
            for student_id, track in (validated.get('destination_track_mapping') or {}).items()
        }
        remarks = validated.get('remarks', 'Promoted to new academic session.')

        with transaction.atomic():
            promotion_log = StudentPromotionLog.objects.create(
                source_session=validated['source_session'],
                destination_session=validated['destination_session'],
                destination_class=validated['destination_class'],
                destination_class_arm=destination_arm if not destination_arm_mapping else None,
                promoted_students_count=0,
                promoted_by=request.user,
                remarks=remarks,
            )
            job = StudentPromotionJob.objects.create(
                source_session=validated['source_session'],
                source_class=validated.get('source_class'),
                source_class_arm=validated.get('source_class_arm'),
                destination_session=validated['destination_session'],
                destination_class=validated['destination_class'],
                destination_class_arm=destination_arm,
                destination_arm_mapping=destination_arm_mapping,
                destination_track_mapping=destination_track_mapping,
                remarks=remarks,
                student_ids=student_ids,
                total_students=len(student_ids),
                chunk_size=chunk_size,
                status=StudentPromotionJob.Status.QUEUED,
                created_by=request.user,
                promotion_log=promotion_log,
            )

        job = promotion_job_queryset().get(pk=job.pk)
        return Response({
            'success': True,
            'message': f'Promotion job created for {job.total_students} student(s).',
            'data': promotion_job_data(job),
        }, status=status.HTTP_201_CREATED)


class StudentPromotionJobStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request, job_id):
        job = get_object_or_404(promotion_job_queryset(), pk=job_id)
        return Response({'success': True, 'data': promotion_job_data(job)})


class StudentPromotionJobProcessNextView(APIView):
    """Process one short, independently committed chunk of a promotion job."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request, job_id):
        try:
            with transaction.atomic():
                job = StudentPromotionJob.objects.select_for_update(of=('self',)).select_related(
                    'source_session', 'source_class', 'source_class_arm',
                    'destination_session', 'destination_class',
                    'destination_class_arm', 'promotion_log', 'created_by',
                ).get(pk=job_id)

                if job.status == StudentPromotionJob.Status.COMPLETED:
                    return Response({
                        'success': True,
                        'message': 'This promotion job has already been completed.',
                        'data': promotion_job_data(job),
                    })

                offset = job.processed_students
                next_ids = job.student_ids[offset:offset + job.chunk_size]
                if not next_ids:
                    job.status = StudentPromotionJob.Status.COMPLETED
                    job.completed_at = job.completed_at or timezone.now()
                    job.failure_message = ''
                    job.save(update_fields=['status', 'completed_at', 'failure_message', 'updated_at'])
                    return Response({
                        'success': True,
                        'message': 'Student promotion completed successfully.',
                        'data': promotion_job_data(job),
                    })

                now = timezone.now()
                job.status = StudentPromotionJob.Status.PROCESSING
                job.started_at = job.started_at or now
                job.failure_message = ''
                job.failure_offset = offset
                job.save(update_fields=[
                    'status', 'started_at', 'failure_message', 'failure_offset', 'updated_at'
                ])

                chunk_student_ids = [UUID(str(student_id)) for student_id in next_ids]
                if not is_super_admin_account(request.user):
                    protected_login_ids = list(
                        Student.objects.filter(
                            pk__in=chunk_student_ids,
                            user__roles__name='SUPER_ADMIN',
                        ).values_list('user__login_id', flat=True)
                    )
                    if protected_login_ids:
                        raise DRFValidationError(
                            'An ADMIN account cannot promote a SUPER_ADMIN student profile: '
                            + ', '.join(protected_login_ids)
                        )

                validated_data = {
                    'source_session': job.source_session,
                    'source_class': job.source_class,
                    'source_class_arm': job.source_class_arm,
                    'destination_session': job.destination_session,
                    'student_ids': chunk_student_ids,
                    'destination_class': job.destination_class,
                    'destination_class_arm': job.destination_class_arm,
                    'destination_arm_mapping': {
                        str(source_key): UUID(str(target_id))
                        for source_key, target_id in (job.destination_arm_mapping or {}).items()
                    },
                    'destination_track_mapping': job.destination_track_mapping or {},
                    'remarks': job.remarks or 'Promoted to new academic session.',
                }
                _promotion_log, promoted_count = promote_students_service(
                    validated_data,
                    admin_user=request.user,
                    promotion_log=job.promotion_log,
                )

                job.processed_students = min(offset + promoted_count, job.total_students)
                job.failure_offset = job.processed_students
                if job.processed_students >= job.total_students:
                    job.status = StudentPromotionJob.Status.COMPLETED
                    job.completed_at = timezone.now()
                else:
                    job.status = StudentPromotionJob.Status.PROCESSING
                job.save(update_fields=[
                    'processed_students', 'failure_offset', 'status', 'completed_at', 'updated_at'
                ])
                response_data = promotion_job_data(job)

            message = (
                'Student promotion completed successfully.'
                if response_data['status'] == StudentPromotionJob.Status.COMPLETED
                else f"Processed {response_data['processed_students']} of {response_data['total_students']} students."
            )
            return Response({'success': True, 'message': message, 'data': response_data})

        except StudentPromotionJob.DoesNotExist:
            return Response({
                'success': False,
                'message': 'The student promotion job was not found.',
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            if isinstance(exc, DjangoValidationError):
                detail = getattr(exc, 'message_dict', None) or exc.messages
                if isinstance(detail, dict):
                    message = '; '.join(
                        f"{field}: {', '.join(str(item) for item in values) if isinstance(values, (list, tuple)) else str(values)}"
                        for field, values in detail.items()
                    )
                elif isinstance(detail, (list, tuple)):
                    message = '; '.join(str(item) for item in detail)
                else:
                    message = str(detail)
                response_status = status.HTTP_400_BAD_REQUEST
            elif isinstance(exc, DRFValidationError):
                message = str(exc.detail)
                response_status = status.HTTP_400_BAD_REQUEST
            else:
                message = str(exc) or 'An unexpected error interrupted this promotion batch.'
                response_status = status.HTTP_500_INTERNAL_SERVER_ERROR

            # The failed chunk's transaction has rolled back. Persist the error
            # separately while retaining the last successfully committed offset.
            StudentPromotionJob.objects.filter(pk=job_id).exclude(
                status=StudentPromotionJob.Status.COMPLETED
            ).update(
                status=StudentPromotionJob.Status.FAILED,
                failure_message=message[:4000],
                failure_offset=F('processed_students'),
                updated_at=timezone.now(),
            )
            job = promotion_job_queryset().filter(pk=job_id).first()
            return Response({
                'success': False,
                'message': message,
                'data': promotion_job_data(job) if job else None,
            }, status=response_status)
