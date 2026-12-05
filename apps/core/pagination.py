from rest_framework.pagination import PageNumberPagination


class StandardResultsSetPagination(PageNumberPagination):
    """Consistent page-number pagination with an optional bounded page size.

    Keeping the default at 20 preserves existing endpoint behaviour. Clients
    that are loading compact lookup/configuration datasets can request a larger
    page (up to 100) to reduce sequential API round trips.
    """

    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100
