import django_filters
from django.contrib.auth import get_user_model

User = get_user_model()


class ParentFilter(django_filters.FilterSet):
    is_active = django_filters.BooleanFilter(field_name='is_active')
    is_verified = django_filters.BooleanFilter(field_name='is_verified')
    has_children = django_filters.BooleanFilter(method='filter_has_children')
    student = django_filters.UUIDFilter(method='filter_student')

    class Meta:
        model = User
        fields = ('is_active', 'is_verified')

    def filter_has_children(self, queryset, name, value):
        queryset = queryset.filter(wards__isnull=not value)
        return queryset.distinct()

    def filter_student(self, queryset, name, value):
        return queryset.filter(wards__student_id=value).distinct()
