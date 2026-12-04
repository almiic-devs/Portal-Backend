from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework import viewsets, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, PermissionDenied
from apps.accounts.permissions import IsAdminOrSuperAdmin
from .models import Timetable, TimetablePeriod, LessonRequirement, TimetableEntry, TeacherAvailability, TimetableNotification
from .services.generator import generate_schedule, validate_existing_entries
from .permissions import TimetableAdminOrReadOnly
from .serializers import TimetableSerializer, TimetablePeriodSerializer, LessonRequirementSerializer, TimetableEntrySerializer, TeacherAvailabilitySerializer, TimetableNotificationSerializer


def _notify_published_timetable(timetable):
    """Create in-app publication notices for affected students, guardians and teachers."""
    from apps.students.models import Student, StudentEnrollment, StudentGuardian

    requirements = timetable.lesson_requirements.filter(is_active=True).select_related('teacher_assignment__staff__user', 'teacher_assignment__class_obj', 'teacher_assignment__class_arm')
    assignments = [row.teacher_assignment for row in requirements]
    staff_user_ids = [assignment.staff.user_id for assignment in assignments]
    class_scope = Q(pk__in=[])
    for assignment in assignments:
        if assignment.class_arm_id:
            class_scope |= Q(class_obj_id=assignment.class_obj_id, class_arm_id=assignment.class_arm_id)
        else:
            class_scope |= Q(class_obj_id=assignment.class_obj_id)
    enrolled_student_ids = list(StudentEnrollment.objects.filter(
        academic_session_id=timetable.session_id,
        status__in=['ENROLLED', 'REPEATING'],
    ).filter(class_scope).values_list('student_id', flat=True).distinct()) if assignments else []
    student_user_ids = list(Student.objects.filter(pk__in=enrolled_student_ids).values_list('user_id', flat=True))
    guardian_user_ids = list(StudentGuardian.objects.filter(
        student_id__in=enrolled_student_ids, receives_notifications=True,
    ).values_list('guardian_id', flat=True).distinct()) if enrolled_student_ids else []
    recipient_ids = set(student_user_ids + guardian_user_ids + staff_user_ids)
    recipient_ids.discard(None)
    if not recipient_ids:
        return 0
    already_notified = set(TimetableNotification.objects.filter(
        timetable=timetable, recipient_id__in=recipient_ids
    ).values_list('recipient_id', flat=True))
    message = f'The {timetable.term.get_name_display()} timetable for {timetable.session.name} is now available (version {timetable.version}).'
    rows = [TimetableNotification(
        recipient_id=user_id, timetable=timetable, title='New school timetable published', message=message
    ) for user_id in recipient_ids - already_notified]
    TimetableNotification.objects.bulk_create(rows, batch_size=500, ignore_conflicts=True)
    return len(rows)


def _portal_schedule_payload(timetable, *, class_obj_id=None, class_arm_id=None, staff_id=None, student=None):
    periods = list(timetable.periods.order_by('day_of_week', 'period_number'))
    entries_qs = TimetableEntry.objects.filter(requirement__timetable=timetable).select_related(
        'requirement__teacher_assignment__staff__user',
        'requirement__teacher_assignment__class_obj',
        'requirement__teacher_assignment__class_arm',
        'requirement__teacher_assignment__subject', 'period',
    ).order_by('period__day_of_week', 'period__period_number')
    if staff_id is not None:
        entries_qs = entries_qs.filter(requirement__teacher_assignment__staff_id=staff_id)
    else:
        entries_qs = entries_qs.filter(requirement__teacher_assignment__class_obj_id=class_obj_id)
        if class_arm_id is not None:
            entries_qs = entries_qs.filter(Q(requirement__teacher_assignment__class_arm_id=class_arm_id) | Q(requirement__teacher_assignment__class_arm__isnull=True))
        else:
            entries_qs = entries_qs.filter(requirement__teacher_assignment__class_arm__isnull=True)
    entries = []
    for entry in entries_qs:
        assignment = entry.requirement.teacher_assignment
        entries.append({
            'id': str(entry.pk), 'day_of_week': entry.period.day_of_week,
            'day_name': entry.period.get_day_of_week_display(),
            'period_number': entry.period.period_number, 'period_label': entry.period.label or f'Period {entry.period.period_number}',
            'start_time': entry.period.start_time.strftime('%H:%M'), 'end_time': entry.period.end_time.strftime('%H:%M'),
            'subject': assignment.subject.name if assignment.subject_id else 'Subject',
            'class_name': assignment.class_obj.name,
            'arm_name': assignment.class_arm.name if assignment.class_arm_id else '',
            'teacher_name': str(assignment.staff), 'teacher_login_id': assignment.staff.user.login_id,
        })
    return {
        'student_id': str(student.pk) if student else None,
        'student_name': f'{student.first_name} {student.last_name}' if student else None,
        'timetable': {
            'id': str(timetable.pk), 'name': timetable.name, 'session_name': timetable.session.name,
            'term_name': timetable.term.get_name_display(), 'version': timetable.version,
            'status': timetable.status,
        },
        'periods': [{
            'id': str(row.pk), 'day_of_week': row.day_of_week, 'day_name': row.get_day_of_week_display(),
            'period_number': row.period_number, 'label': row.label, 'start_time': row.start_time.strftime('%H:%M'),
            'end_time': row.end_time.strftime('%H:%M'), 'kind': row.kind,
        } for row in periods],
        'entries': entries,
    }


def _require_draft(timetable):
    if not timetable or timetable.status != Timetable.Status.DRAFT:
        raise PermissionDenied('Only draft timetables can be configured. Create a new draft version to make changes.')


class TimetableViewSet(viewsets.ModelViewSet):
    queryset = Timetable.objects.select_related('session', 'term').annotate(
        _period_count=Count('periods', distinct=True),
        _requirement_count=Count('lesson_requirements', distinct=True),
    ).order_by('-created_at')
    serializer_class = TimetableSerializer
    permission_classes = [permissions.IsAuthenticated, TimetableAdminOrReadOnly]
    filterset_fields = ['session', 'term', 'status']
    search_fields = ['name', 'session__name', 'term__name']
    ordering_fields = ['created_at', 'name', 'version']

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def publish(self, request, pk=None):
        with transaction.atomic():
            selected_timetable = self.get_object()
            timetable = Timetable.objects.select_for_update().select_related('session', 'term').get(pk=selected_timetable.pk)
            _require_draft(timetable)
            if not timetable.periods.exists():
                raise ValidationError({'detail': 'Add timetable periods before publishing.'})
            active_requirements = list(timetable.lesson_requirements.filter(is_active=True).select_related(
                'teacher_assignment__staff__user', 'teacher_assignment__class_obj',
                'teacher_assignment__class_arm', 'teacher_assignment__subject',
            ).annotate(scheduled_count=Count('entries')))
            if not active_requirements:
                raise ValidationError({'detail': 'Add lesson requirements before publishing.'})
            invalid_requirements = [
                str(row.pk) for row in active_requirements
                if not row.teacher_assignment.is_active
                or row.teacher_assignment.academic_session_id != timetable.session_id
                or row.teacher_assignment.assignment_type != 'SUBJECT_TEACHER'
                or not row.teacher_assignment.subject_id
                or not row.teacher_assignment.staff.user.is_active
            ]
            if invalid_requirements:
                raise ValidationError({'detail': 'Some active lesson requirements reference inactive or invalid teaching assignments.', 'invalid_requirement_ids': invalid_requirements})
            incomplete = [
                {'requirement_id': str(row.pk), 'required': row.lessons_per_week, 'scheduled': row.scheduled_count}
                for row in active_requirements if row.scheduled_count != row.lessons_per_week
            ]
            if incomplete:
                raise ValidationError({'detail': 'Generate a complete timetable before publishing. Some lesson requirements are not fully scheduled.', 'incomplete_requirements': incomplete})
            if timetable.lesson_requirements.filter(is_active=False, entries__isnull=False).exists():
                raise ValidationError({'detail': 'This timetable contains placements for inactive lesson requirements. Regenerate the draft before publishing.'})
            entries = list(TimetableEntry.objects.filter(requirement__timetable=timetable).select_related(
                'requirement__teacher_assignment__staff', 'requirement__teacher_assignment__class_obj',
                'requirement__teacher_assignment__class_arm', 'period',
            ))
            invalid_entries = [str(row.pk) for row in entries if row.period.kind != TimetablePeriod.Kind.LESSON or row.period.timetable_id != timetable.pk or row.requirement.timetable_id != timetable.pk]
            if invalid_entries:
                raise ValidationError({'detail': 'Some lesson placements reference an invalid period or timetable. Regenerate the draft before publishing.', 'invalid_entry_ids': invalid_entries})
            conflicts = validate_existing_entries(entries)
            if conflicts:
                raise ValidationError({'detail': 'Resolve all teacher and class conflicts before publishing.', 'conflicts': conflicts})
            Timetable.objects.filter(
                session=timetable.session, term=timetable.term, status=Timetable.Status.PUBLISHED
            ).exclude(pk=timetable.pk).update(status=Timetable.Status.ARCHIVED)
            timetable.status = Timetable.Status.PUBLISHED
            timetable.save(update_fields=['status', 'updated_at'])
            _notify_published_timetable(timetable)
        timetable = self.get_queryset().get(pk=timetable.pk)
        return Response(self.get_serializer(timetable).data)

    @action(detail=True, methods=['get'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def versions(self, request, pk=None):
        timetable = self.get_object()
        rows = self.get_queryset().filter(session=timetable.session, term=timetable.term).order_by('-version')
        return Response(self.get_serializer(rows, many=True).data)

    @action(detail=True, methods=['post'], url_path='create-version', permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def create_version(self, request, pk=None):
        """Clone this timetable into a new editable draft version."""
        with transaction.atomic():
            source = Timetable.objects.select_for_update().select_related('session', 'term').get(pk=self.get_object().pk)
            next_version = (Timetable.objects.filter(session=source.session, term=source.term).aggregate(value=Max('version'))['value'] or 0) + 1
            draft = Timetable.objects.create(
                session=source.session, term=source.term, name=source.name,
                status=Timetable.Status.DRAFT, version=next_version,
                notes=source.notes,
            )
            period_map = {}
            for old in source.periods.all().order_by('day_of_week', 'period_number'):
                new = TimetablePeriod.objects.create(
                    timetable=draft, day_of_week=old.day_of_week, period_number=old.period_number,
                    label=old.label, start_time=old.start_time, end_time=old.end_time, kind=old.kind,
                )
                period_map[old.pk] = new
            requirement_map = {}
            for old in source.lesson_requirements.all().select_related('teacher_assignment'):
                new = LessonRequirement.objects.create(
                    timetable=draft, teacher_assignment=old.teacher_assignment,
                    lessons_per_week=old.lessons_per_week, consecutive_periods=old.consecutive_periods,
                    is_active=old.is_active, notes=old.notes,
                )
                requirement_map[old.pk] = new
            for old in source.teacher_availability.all():
                TeacherAvailability.objects.create(
                    timetable=draft, staff=old.staff, day_of_week=old.day_of_week,
                    start_time=old.start_time, end_time=old.end_time,
                    is_available=old.is_available, notes=old.notes,
                )
            TimetableEntry.objects.bulk_create([
                TimetableEntry(requirement=requirement_map[row.requirement_id], period=period_map[row.period_id])
                for row in TimetableEntry.objects.filter(requirement__timetable=source).select_related('requirement', 'period')
                if row.requirement_id in requirement_map and row.period_id in period_map
            ], batch_size=500)
        draft = self.get_queryset().get(pk=draft.pk)
        return Response(self.get_serializer(draft).data, status=201)

    @action(detail=False, methods=['get'], url_path='my-schedule', permission_classes=[permissions.IsAuthenticated])
    def my_schedule(self, request):
        """Return only the authenticated user's published timetable scope."""
        from apps.students.models import StudentEnrollment, StudentGuardian
        user = request.user
        role_names = set(user.roles.values_list('name', flat=True))
        schedules = []
        if 'STUDENT' in role_names and hasattr(user, 'student_profile'):
            student = user.student_profile
            enrollments = StudentEnrollment.objects.filter(
                student=student, status__in=['ENROLLED', 'REPEATING']
            ).select_related('academic_session', 'academic_term', 'class_obj', 'class_arm').order_by('-academic_session__start_date')
            for enrollment in enrollments:
                qs = Timetable.objects.filter(session=enrollment.academic_session, status=Timetable.Status.PUBLISHED)
                if enrollment.academic_term_id:
                    qs = qs.filter(term_id=enrollment.academic_term_id)
                else:
                    current_term = enrollment.academic_session.terms.filter(is_current=True).first()
                    if current_term:
                        qs = qs.filter(term=current_term)
                timetable = qs.order_by('-term__start_date', '-version').first()
                if timetable:
                    schedules.append(_portal_schedule_payload(timetable, class_obj_id=enrollment.class_obj_id, class_arm_id=enrollment.class_arm_id, student=student))
        elif 'PARENT' in role_names:
            links = StudentGuardian.objects.filter(guardian=user).select_related('student')
            requested_student = request.query_params.get('student_id')
            if requested_student:
                links = links.filter(student_id=requested_student)
            if not links.exists():
                raise PermissionDenied('No linked student was found for this parent account.')
            for link in links:
                enrollments = StudentEnrollment.objects.filter(
                    student=link.student, status__in=['ENROLLED', 'REPEATING']
                ).select_related('academic_session', 'academic_term', 'class_obj', 'class_arm').order_by('-academic_session__start_date')
                for enrollment in enrollments:
                    qs = Timetable.objects.filter(session=enrollment.academic_session, status=Timetable.Status.PUBLISHED)
                    if enrollment.academic_term_id:
                        qs = qs.filter(term_id=enrollment.academic_term_id)
                    else:
                        current_term = enrollment.academic_session.terms.filter(is_current=True).first()
                        if current_term:
                            qs = qs.filter(term=current_term)
                    timetable = qs.order_by('-term__start_date', '-version').first()
                    if timetable:
                        schedules.append(_portal_schedule_payload(timetable, class_obj_id=enrollment.class_obj_id, class_arm_id=enrollment.class_arm_id, student=link.student))
        elif 'STAFF' in role_names and hasattr(user, 'staff_profile'):
            staff = user.staff_profile
            session_ids = staff.teaching_assignments.filter(is_active=True).values_list('academic_session_id', flat=True).distinct()
            for timetable in Timetable.objects.filter(session_id__in=session_ids, status=Timetable.Status.PUBLISHED).select_related('session', 'term').order_by('-session__start_date', '-version'):
                schedules.append(_portal_schedule_payload(timetable, staff_id=staff.pk))
        else:
            raise PermissionDenied('This account does not have access to a timetable portal.')
        return Response({'schedules': schedules})

    @action(detail=True, methods=['post'], url_path='regenerate-selected', permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def regenerate_selected(self, request, pk=None):
        """Regenerate only selected lesson requirements and reserve all other placements."""
        raw_ids = request.data.get('requirement_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValidationError({'requirement_ids': 'Select at least one lesson requirement to regenerate.'})
        with transaction.atomic():
            timetable = Timetable.objects.select_for_update().get(pk=self.get_object().pk)
            _require_draft(timetable)
            selected = list(LessonRequirement.objects.filter(
                timetable=timetable, is_active=True, pk__in=raw_ids
            ).select_related('teacher_assignment__staff__user', 'teacher_assignment__class_obj', 'teacher_assignment__class_arm', 'teacher_assignment__subject'))
            if len(selected) != len(set(str(value) for value in raw_ids)):
                raise ValidationError({'requirement_ids': 'One or more selected requirements are invalid, inactive or belong to another timetable.'})
            invalid_selected = [str(row.pk) for row in selected if
                not row.teacher_assignment.is_active
                or row.teacher_assignment.academic_session_id != timetable.session_id
                or row.teacher_assignment.assignment_type != 'SUBJECT_TEACHER'
                or not row.teacher_assignment.subject_id
                or not row.teacher_assignment.staff.user.is_active
            ]
            if invalid_selected:
                raise ValidationError({'detail': 'Some selected requirements reference inactive or invalid teaching assignments.', 'invalid_requirement_ids': invalid_selected})
            reserved = list(TimetableEntry.objects.filter(requirement__timetable=timetable).exclude(
                requirement__in=selected
            ).select_related('requirement__teacher_assignment__staff', 'requirement__teacher_assignment__class_obj', 'requirement__teacher_assignment__class_arm', 'period'))
            existing_conflicts = validate_existing_entries(reserved)
            if existing_conflicts:
                raise ValidationError({'detail': 'Existing lessons outside the selected scope contain conflicts. Resolve them before selective regeneration.', 'conflicts': existing_conflicts})
            periods = list(timetable.periods.order_by('day_of_week', 'period_number'))
            availability = list(timetable.teacher_availability.all())
            result = generate_schedule(requirements=selected, periods=periods, availability=availability, reserved_entries=reserved)
            if not result['ok']:
                raise ValidationError({'detail': result['reason'], 'diagnostics': result.get('diagnostics', []), 'search_nodes': result.get('search_nodes', 0), 'search_limited': result.get('search_limited', False)})
            candidate_entries = [TimetableEntry(requirement=requirement, period=period) for requirement, period in result['placements']]
            conflicts = validate_existing_entries([*reserved, *candidate_entries])
            if conflicts:
                raise ValidationError({'detail': 'The proposed selective regeneration conflicts with preserved lessons.', 'conflicts': conflicts})
            TimetableEntry.objects.filter(requirement__in=selected).delete()
            TimetableEntry.objects.bulk_create(candidate_entries, batch_size=500)
        return Response({'status': 'REGENERATED', 'selected_requirements': len(selected), 'requested_periods': result.get('requested_periods', len(candidate_entries)), 'scheduled_periods': len(candidate_entries), 'search_nodes': result.get('search_nodes', 0), 'elapsed_seconds': result.get('elapsed_seconds', 0)})

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def archive(self, request, pk=None):
        timetable = self.get_object()
        timetable.status = Timetable.Status.ARCHIVED
        timetable.save(update_fields=['status', 'updated_at'])
        return Response(self.get_serializer(timetable).data)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def generate(self, request, pk=None):
        """Generate a complete draft schedule atomically.

        Existing entries are never silently overwritten. The caller must send
        replace_existing=true to explicitly replace a previously generated or
        manually created draft schedule.
        """
        replace_existing = request.data.get('replace_existing', False)
        if isinstance(replace_existing, str):
            replace_existing = replace_existing.strip().lower() in {'1', 'true', 'yes'}
        else:
            replace_existing = bool(replace_existing)

        with transaction.atomic():
            selected_timetable = self.get_object()
            timetable = Timetable.objects.select_for_update().select_related('session', 'term').get(pk=selected_timetable.pk)
            _require_draft(timetable)
            existing_entries = TimetableEntry.objects.filter(requirement__timetable=timetable)
            if existing_entries.exists() and not replace_existing:
                raise ValidationError({
                    'detail': 'This timetable already contains lesson entries. Confirm replacement to generate a new schedule.',
                    'existing_entries': existing_entries.count(),
                    'replace_existing_required': True,
                })

            requirements = list(
                LessonRequirement.objects.filter(timetable=timetable, is_active=True)
                .select_related(
                    'teacher_assignment__staff__user',
                    'teacher_assignment__class_obj',
                    'teacher_assignment__class_arm',
                    'teacher_assignment__subject',
                )
                .order_by('id')
            )
            if not requirements:
                raise ValidationError({'detail': 'Add at least one active weekly lesson requirement before generating a timetable.'})

            # The assignment is the source of truth: only active subject-teacher
            # assignments in this timetable's session can be scheduled.
            invalid = [
                row for row in requirements
                if not row.teacher_assignment.is_active
                or row.teacher_assignment.academic_session_id != timetable.session_id
                or row.teacher_assignment.assignment_type != 'SUBJECT_TEACHER'
                or not row.teacher_assignment.subject_id
                or not row.teacher_assignment.staff.user.is_active
            ]
            if invalid:
                raise ValidationError({
                    'detail': 'Some lesson requirements reference inactive or invalid teaching assignments. Review the lesson requirements before generating.',
                    'invalid_requirement_ids': [str(row.pk) for row in invalid],
                })

            periods = list(TimetablePeriod.objects.filter(timetable=timetable).order_by('day_of_week', 'period_number'))
            availability = list(TeacherAvailability.objects.filter(timetable=timetable).order_by('staff_id', 'day_of_week', 'start_time'))
            result = generate_schedule(requirements=requirements, periods=periods, availability=availability)
            if not result['ok']:
                raise ValidationError({
                    'detail': result['reason'],
                    'diagnostics': result.get('diagnostics', []),
                    'requested_periods': result.get('requested_periods', 0),
                    'available_lesson_periods': result.get('available_lesson_periods', 0),
                    'search_nodes': result.get('search_nodes', 0),
                    'search_limited': result.get('search_limited', False),
                })

            if replace_existing:
                existing_entries.delete()
            entries = [TimetableEntry(requirement=requirement, period=period) for requirement, period in result['placements']]
            TimetableEntry.objects.bulk_create(entries, batch_size=500)

        return Response({
            'timetable_id': str(timetable.pk),
            'status': 'GENERATED',
            'requested_periods': result['requested_periods'],
            'scheduled_periods': result['scheduled_periods'],
            'available_lesson_periods': result['available_lesson_periods'],
            'search_nodes': result['search_nodes'],
            'elapsed_seconds': result['elapsed_seconds'],
            'replaced_existing': replace_existing,
            'message': 'A complete conflict-free draft timetable was generated successfully.',
        }, status=200)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin], url_path='edit-entry')
    def edit_entry(self, request, pk=None):
        """Move one lesson, or atomically swap it with another lesson in a draft timetable."""
        entry_id = request.data.get('entry_id')
        target_period_id = request.data.get('target_period_id')
        swap_entry_id = request.data.get('swap_entry_id')
        if not entry_id or not target_period_id:
            raise ValidationError({'detail': 'Provide entry_id and target_period_id.'})

        with transaction.atomic():
            selected = self.get_object()
            timetable = Timetable.objects.select_for_update().get(pk=selected.pk)
            _require_draft(timetable)
            entries = list(TimetableEntry.objects.select_for_update().filter(
                requirement__timetable=timetable
            ).select_related(
                'requirement__teacher_assignment__staff',
                'requirement__teacher_assignment__class_obj',
                'requirement__teacher_assignment__class_arm',
                'period',
            ))
            by_id = {str(row.pk): row for row in entries}
            moving = by_id.get(str(entry_id))
            if not moving:
                raise ValidationError({'entry_id': 'The lesson entry does not belong to this timetable.'})
            target = TimetablePeriod.objects.filter(pk=target_period_id, timetable=timetable).first()
            if not target:
                raise ValidationError({'target_period_id': 'Select a period belonging to this timetable.'})
            if target.kind != TimetablePeriod.Kind.LESSON:
                raise ValidationError({'target_period_id': 'Lessons can only be moved into lesson periods.'})
            if moving.period_id == target.pk:
                return Response({'detail': 'The lesson is already in the selected period.', 'entries': []})

            swapping = by_id.get(str(swap_entry_id)) if swap_entry_id else None
            if swap_entry_id and not swapping:
                raise ValidationError({'swap_entry_id': 'The lesson to swap does not belong to this timetable.'})
            if swapping and swapping.pk == moving.pk:
                raise ValidationError({'swap_entry_id': 'A lesson cannot be swapped with itself.'})
            if swapping and swapping.period_id != target.pk:
                raise ValidationError({'swap_entry_id': 'The selected lesson is no longer in the target period. Refresh and try again.'})

            proposed = [row for row in entries if row.pk not in {moving.pk, swapping.pk if swapping else None}]
            moved_candidate = TimetableEntry(requirement=moving.requirement, period=target)
            proposed.append(moved_candidate)
            if swapping:
                proposed.append(TimetableEntry(requirement=swapping.requirement, period=moving.period))

            conflicts = validate_existing_entries(proposed)
            if conflicts:
                raise ValidationError({
                    'detail': 'This change would create a teacher or class timetable conflict.',
                    'conflicts': conflicts,
                })

            availability = list(TeacherAvailability.objects.filter(
                timetable=timetable,
                staff_id__in=[moving.requirement.teacher_assignment.staff_id] + ([swapping.requirement.teacher_assignment.staff_id] if swapping else []),
            ))
            def availability_allows(staff_id, period):
                windows = [row for row in availability if row.staff_id == staff_id and row.day_of_week == period.day_of_week]
                if not windows:
                    return True
                allowed = [row for row in windows if row.is_available]
                blocked = [row for row in windows if not row.is_available]
                if allowed and not any(row.start_time <= period.start_time and row.end_time >= period.end_time for row in allowed):
                    return False
                return not any(row.start_time < period.end_time and row.end_time > period.start_time for row in blocked)

            moves = [(moving, target)]
            if swapping:
                moves.append((swapping, moving.period))
            for row, period in moves:
                staff_id = row.requirement.teacher_assignment.staff_id
                if not availability_allows(staff_id, period):
                    raise ValidationError({'detail': f'The teacher is not available for {period.get_day_of_week_display()} {period.start_time}-{period.end_time}.'})

            # Delete and recreate together so the unique (requirement, period)
            # constraint is respected for swaps without exposing a partial state.
            ids_to_replace = [moving.pk] + ([swapping.pk] if swapping else [])
            TimetableEntry.objects.filter(pk__in=ids_to_replace).delete()
            replacements = [TimetableEntry(requirement=row.requirement, period=period) for row, period in moves]
            saved = TimetableEntry.objects.bulk_create(replacements)

        return Response({
            'detail': 'Timetable lesson updated successfully.',
            'entries': TimetableEntrySerializer(saved, many=True).data,
        }, status=200)


class TimetableNotificationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TimetableNotificationSerializer
    permission_classes = [permissions.IsAuthenticated]
    queryset = TimetableNotification.objects.none()

    def get_queryset(self):
        return TimetableNotification.objects.filter(recipient=self.request.user).select_related('timetable')

    def list(self, request, *args, **kwargs):
        rows = self.get_queryset()[:100]
        return Response([{
            'id': str(row.pk), 'title': row.title, 'message': row.message,
            'is_read': row.is_read, 'created_at': row.created_at,
            'timetable_id': str(row.timetable_id) if row.timetable_id else None,
        } for row in rows])

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        row = self.get_object()
        if not row.is_read:
            row.is_read = True
            row.read_at = timezone.now()
            row.save(update_fields=['is_read', 'read_at', 'updated_at'])
        return Response({'id': str(row.pk), 'is_read': row.is_read})


class TimetablePeriodViewSet(viewsets.ModelViewSet):
    queryset = TimetablePeriod.objects.select_related('timetable').all()
    serializer_class = TimetablePeriodSerializer
    permission_classes = [permissions.IsAuthenticated, TimetableAdminOrReadOnly]
    filterset_fields = ['timetable', 'day_of_week', 'kind']
    ordering_fields = ['day_of_week', 'period_number', 'start_time']

    def perform_create(self, serializer):
        _require_draft(serializer.validated_data.get('timetable'))
        serializer.save()

    def perform_update(self, serializer):
        _require_draft(serializer.validated_data.get('timetable', serializer.instance.timetable))
        serializer.save()

    def perform_destroy(self, instance):
        _require_draft(instance.timetable)
        instance.delete()

    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin], url_path='bulk-create')
    def bulk_create(self, request):
        timetable_id = request.data.get('timetable')
        days = request.data.get('days')
        slots = request.data.get('periods')
        if not timetable_id or not isinstance(days, list) or not days or not isinstance(slots, list) or not slots:
            raise ValidationError({'detail': 'Provide timetable, a non-empty days array and a non-empty periods array.'})
        timetable = Timetable.objects.filter(pk=timetable_id, status=Timetable.Status.DRAFT).first()
        if not timetable:
            raise ValidationError({'timetable': 'A draft timetable is required.'})
        try:
            day_values = sorted({int(day) for day in days})
        except (TypeError, ValueError):
            raise ValidationError({'days': 'Days must be weekday numbers from 1 to 7.'})
        if any(day < 1 or day > 7 for day in day_values):
            raise ValidationError({'days': 'Days must be weekday numbers from 1 to 7.'})
        # Validate the template itself before touching the database.
        normalised = []
        for index, slot in enumerate(slots):
            if not isinstance(slot, dict):
                raise ValidationError({'periods': f'Period at index {index} must be an object.'})
            data = {**slot, 'timetable': str(timetable.pk), 'day_of_week': day_values[0]}
            serializer = TimetablePeriodSerializer(data=data)
            serializer.is_valid(raise_exception=True)
            normalised.append(serializer.validated_data)
        period_numbers = [row['period_number'] for row in normalised]
        if len(period_numbers) != len(set(period_numbers)):
            raise ValidationError({'periods': 'Each daily period must have a unique period number.'})
        if TimetablePeriod.objects.filter(timetable=timetable, day_of_week__in=day_values, period_number__in=period_numbers).exists():
            raise ValidationError({'periods': 'One or more selected days already contain these period numbers. Remove the existing periods before applying this template.'})
        normalised.sort(key=lambda row: (row['start_time'], row['end_time']))
        for previous, current in zip(normalised, normalised[1:]):
            if current['start_time'] < previous['end_time']:
                raise ValidationError({'periods': 'The supplied period template contains overlapping time ranges.'})
        created = []
        with transaction.atomic():
            for day in day_values:
                for row in normalised:
                    payload = {
                        'timetable': str(timetable.pk), 'day_of_week': day,
                        'period_number': row['period_number'], 'label': row.get('label', ''),
                        'start_time': row['start_time'].isoformat(), 'end_time': row['end_time'].isoformat(),
                        'kind': row.get('kind', TimetablePeriod.Kind.LESSON),
                    }
                    serializer = TimetablePeriodSerializer(data=payload)
                    serializer.is_valid(raise_exception=True)
                    created.append(serializer.save())
        return Response(TimetablePeriodSerializer(created, many=True).data, status=201)


class LessonRequirementViewSet(viewsets.ModelViewSet):
    queryset = LessonRequirement.objects.select_related(
        'timetable', 'teacher_assignment__staff__user', 'teacher_assignment__class_obj',
        'teacher_assignment__class_arm', 'teacher_assignment__subject',
    ).all()
    serializer_class = LessonRequirementSerializer
    permission_classes = [permissions.IsAuthenticated, TimetableAdminOrReadOnly]
    filterset_fields = ['timetable', 'teacher_assignment', 'is_active']
    ordering_fields = ['lessons_per_week', 'created_at']

    def perform_create(self, serializer):
        _require_draft(serializer.validated_data.get('timetable'))
        serializer.save()

    def perform_update(self, serializer):
        _require_draft(serializer.validated_data.get('timetable', serializer.instance.timetable))
        serializer.save()

    def perform_destroy(self, instance):
        _require_draft(instance.timetable)
        instance.delete()


class TimetableEntryViewSet(viewsets.ModelViewSet):
    queryset = TimetableEntry.objects.select_related(
        'requirement__teacher_assignment__staff__user', 'requirement__teacher_assignment__class_obj',
        'requirement__teacher_assignment__class_arm', 'requirement__teacher_assignment__subject',
        'period',
    ).all()
    serializer_class = TimetableEntrySerializer
    permission_classes = [permissions.IsAuthenticated, TimetableAdminOrReadOnly]
    filterset_fields = ['requirement__timetable', 'period__day_of_week', 'period']
    ordering_fields = ['period__day_of_week', 'period__period_number']

    def _save_with_conflict_check(self, serializer, instance=None):
        requirement = serializer.validated_data.get('requirement', instance.requirement if instance else None)
        period = serializer.validated_data.get('period', instance.period if instance else None)
        with transaction.atomic():
            timetable = Timetable.objects.select_for_update().get(pk=requirement.timetable_id)
            _require_draft(timetable)
            existing = list(TimetableEntry.objects.filter(period=period).exclude(pk=instance.pk if instance else None).select_related(
                'requirement__teacher_assignment__staff', 'requirement__teacher_assignment__class_obj',
                'requirement__teacher_assignment__class_arm', 'period',
            ))
            candidate = TimetableEntry(requirement=requirement, period=period)
            conflicts = validate_existing_entries([*existing, candidate])
            if conflicts:
                raise ValidationError({'detail': 'This lesson conflicts with an existing teacher or class assignment.', 'conflicts': conflicts})
            serializer.save()

    def perform_create(self, serializer):
        self._save_with_conflict_check(serializer)

    def perform_update(self, serializer):
        self._save_with_conflict_check(serializer, serializer.instance)

    def perform_destroy(self, instance):
        _require_draft(instance.requirement.timetable)
        instance.delete()


class TeacherAvailabilityViewSet(viewsets.ModelViewSet):
    queryset = TeacherAvailability.objects.select_related('timetable', 'staff__user').all()
    serializer_class = TeacherAvailabilitySerializer
    permission_classes = [permissions.IsAuthenticated, TimetableAdminOrReadOnly]
    filterset_fields = ['timetable', 'staff', 'day_of_week', 'is_available']
    ordering_fields = ['day_of_week', 'start_time']

    def perform_create(self, serializer):
        _require_draft(serializer.validated_data.get('timetable'))
        serializer.save()

    def perform_update(self, serializer):
        _require_draft(serializer.validated_data.get('timetable', serializer.instance.timetable))
        serializer.save()

    def perform_destroy(self, instance):
        _require_draft(instance.timetable)
        instance.delete()
