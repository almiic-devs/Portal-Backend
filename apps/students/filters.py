import django_filters
from django.db.models import Exists, OuterRef

from .models import Student, StudentEnrollment


class StudentFilter(django_filters.FilterSet):
    status = django_filters.CharFilter(lookup_expr='iexact')
    gender = django_filters.CharFilter(lookup_expr='iexact')
    state_of_origin = django_filters.CharFilter(lookup_expr='icontains')
    admission_year = django_filters.NumberFilter(field_name='admission_date', lookup_expr='year')

    # These filters all belong to one StudentEnrollment row. They are applied
    # together in filter_queryset() through Exists(), rather than as separate
    # reverse-relation joins that could match different historical enrollments.
    class_id = django_filters.UUIDFilter()
    session_id = django_filters.UUIDFilter()
    class_arm = django_filters.UUIDFilter()
    academic_track = django_filters.ChoiceFilter(
        choices=StudentEnrollment.AcademicTrack.choices,
    )

    ENROLLMENT_FILTER_FIELDS = {
        'class_id': 'class_obj_id',
        'session_id': 'academic_session_id',
        'class_arm': 'class_arm_id',
        'academic_track': 'academic_track',
    }

    class Meta:
        model = Student
        fields = ['status', 'gender', 'state_of_origin']

    def filter_queryset(self, queryset):
        """Apply enrollment criteria to one matching enrollment record.

        A student can have many historical enrollments. Chaining independent
        filters such as enrollments__class_obj and
        enrollments__academic_session can create separate joins and
        accidentally combine a class from one session with another session.

        A correlated EXISTS keeps the session, class, arm and academic track
        constraints on the same StudentEnrollment row and avoids duplicate
        Student rows from multi-valued joins.
        """
        enrollment_filters = {}

        for filter_name, model_field in self.ENROLLMENT_FILTER_FIELDS.items():
            value = self.form.cleaned_data.get(filter_name)
            if value is not None and value != '':
                enrollment_filters[model_field] = value

        # Keep ordinary Student fields on the normal django-filter path.
        for name, value in self.form.cleaned_data.items():
            if name in self.ENROLLMENT_FILTER_FIELDS or value is None or value == '':
                continue
            queryset = self.filters[name].filter(queryset, value)

        if enrollment_filters:
            matching_enrollments = StudentEnrollment.objects.filter(
                student_id=OuterRef('pk'),
                **enrollment_filters,
            )
            queryset = queryset.filter(Exists(matching_enrollments))

        return queryset
