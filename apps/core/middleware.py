"""Temporary diagnostics for the AL-MIIC student-list API.

Logs connection acquisition time, SQL query count/time, and total request time.
Only instruments GET /api/v1/students/; does not change the API response.
Remove this middleware after the performance investigation.
"""
import logging
import time

from django.db import connection

logger = logging.getLogger("django.request")


class StudentListPerformanceMiddleware:
    TARGET_PATH = "/api/v1/students/"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method != "GET" or request.path.rstrip("/") != self.TARGET_PATH.rstrip("/"):
            return self.get_response(request)

        request_started = time.perf_counter()
        connection_started = time.perf_counter()
        connection_error = None

        try:
            # Force connection acquisition here so its latency is measured
            # separately from SQL execution and the rest of the request.
            connection.ensure_connection()
        except Exception as exc:
            connection_error = type(exc).__name__
            logger.exception("STUDENT_LIST_DIAGNOSTIC connection acquisition failed")
            raise

        connection_ms = (time.perf_counter() - connection_started) * 1000
        query_count = 0
        sql_total_ms = 0.0
        slowest_query_ms = 0.0
        slowest_query = ""

        def record_query(execute, sql, params, many, context):
            nonlocal query_count, sql_total_ms, slowest_query_ms, slowest_query
            started = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                elapsed_ms = (time.perf_counter() - started) * 1000
                query_count += 1
                sql_total_ms += elapsed_ms
                if elapsed_ms > slowest_query_ms:
                    slowest_query_ms = elapsed_ms
                    # SQL text only; deliberately do not log parameter values.
                    slowest_query = " ".join(str(sql).split())[:700]

        status_code = 500
        try:
            with connection.execute_wrapper(record_query):
                response = self.get_response(request)
            status_code = getattr(response, "status_code", 200)
            return response
        finally:
            total_ms = (time.perf_counter() - request_started) * 1000
            logger.warning(
                "STUDENT_LIST_DIAGNOSTIC path=%s status=%s total_ms=%.1f "
                "connection_ms=%.1f query_count=%s sql_total_ms=%.1f "
                "slowest_query_ms=%.1f connection_error=%s slowest_sql=%s",
                request.path,
                status_code,
                total_ms,
                connection_ms,
                query_count,
                sql_total_ms,
                slowest_query_ms,
                connection_error or "none",
                slowest_query or "none",
            )
