from django.test import SimpleTestCase
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from .pagination import TeacherAssignmentPagination


class TeacherAssignmentPaginationTests(SimpleTestCase):
    def test_default_page_size_is_twenty(self):
        paginator = TeacherAssignmentPagination()
        request = Request(APIRequestFactory().get("/api/v1/staff/assignments/"))

        self.assertEqual(paginator.get_page_size(request), 20)

    def test_requested_page_size_cannot_exceed_twenty(self):
        paginator = TeacherAssignmentPagination()
        request = Request(APIRequestFactory().get(
            "/api/v1/staff/assignments/", {"page_size": 100}
        ))

        self.assertEqual(paginator.get_page_size(request), 20)

    def test_smaller_requested_page_size_is_honoured(self):
        paginator = TeacherAssignmentPagination()
        request = Request(APIRequestFactory().get(
            "/api/v1/staff/assignments/", {"page_size": 5}
        ))

        self.assertEqual(paginator.get_page_size(request), 5)
