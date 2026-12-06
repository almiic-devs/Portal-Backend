from rest_framework.pagination import PageNumberPagination


class TeacherAssignmentPagination(PageNumberPagination):
    """Bound assignment-list responses to a maximum of 20 records per page."""

    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 20
