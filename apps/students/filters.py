import django_filters
from django.db.models import Exists, OuterRef
from .models import Student, StudentEnrollment

class StudentFilter(django_filters.FilterSet):
    status = django_filters.CharFilter(lookup_expr='iexact')
    account_active = django_filters.BooleanFilter(field_name='user__is_active')
    gender = django_filters.CharFilter(lookup_expr='iexact')
    state_of_origin = django_filters.CharFilter(lookup_expr='icontains')
    admission_year = django_filters.NumberFilter(field_name='admission_date', lookup_expr='year')
    class_id = django_filters.UUIDFilter(method='filter_by_class')
    session_id = django_filters.UUIDFilter(method='filter_by_session')
    academic_track = django_filters.ChoiceFilter(
        choices=StudentEnrollment.AcademicTrack.choices,
        method='filter_by_academic_track',
    )
    class_arm_id = django_filters.UUIDFilter(method='filter_by_class_arm')
    # Backwards-compatible alias used by older portal pages.
    class_arm = django_filters.UUIDFilter(method='filter_by_class_arm')
    enrollment_status = django_filters.CharFilter(method='filter_by_enrollment_status')

    class Meta:
        model = Student
        fields = ['status', 'gender', 'state_of_origin']

    def _matching_enrollments(self, **criteria):
        # If class/session filters are both present, they must describe the
        # same enrollment row rather than separate historical enrollments.
        cleaned_data = self.form.cleaned_data
        session_id = cleaned_data.get('session_id')
        class_id = cleaned_data.get('class_id')

        if session_id:
            criteria.setdefault('academic_session_id', session_id)
        if class_id:
            criteria.setdefault('class_obj_id', class_id)

        return StudentEnrollment.objects.filter(
            student_id=OuterRef('pk'),
            **criteria,
        )

    def filter_by_class(self, queryset, name, value):
        return queryset.filter(Exists(
            self._matching_enrollments(class_obj_id=value)
        ))

    def filter_by_session(self, queryset, name, value):
        return queryset.filter(Exists(
            self._matching_enrollments(academic_session_id=value)
        ))

    def filter_by_academic_track(self, queryset, name, value):
        # Track is an enrollment-level value. EXISTS avoids duplicate Student
        # rows and ensures the selected track belongs to the selected session.
        return queryset.filter(Exists(
            self._matching_enrollments(academic_track=value)
        ))

    def filter_by_class_arm(self, queryset, name, value):
        # Class arms are enrollment-level values. Keep this predicate inside
        # EXISTS so class, arm and session filters must match the same
        # enrollment record and cannot mix a student's historical placements.
        return queryset.filter(Exists(
            self._matching_enrollments(class_arm_id=value)
        ))

    def filter_by_enrollment_status(self, queryset, name, value):
        statuses = [item.strip().upper() for item in (value or '').split(',') if item.strip()]
        allowed = {choice for choice, _label in StudentEnrollment.EnrollmentStatus.choices}
        if not statuses or any(item not in allowed for item in statuses):
            return queryset.none()
        return queryset.filter(Exists(
            self._matching_enrollments(status__in=statuses)
        ))
