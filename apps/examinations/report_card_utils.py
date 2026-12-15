"""Shared report-card completeness rules used by API and release workflow."""

from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS


def report_card_details_complete(summary) -> bool:
    """Return whether all required non-academic report-card details are present.

    A report card is complete when attendance totals, every affective and
    psychomotor rating, and the class-teacher remark have been recorded.
    Principal remarks remain optional.
    """
    examination = getattr(summary, 'examination', None)
    total_days = (
        examination.total_school_days
        if examination is not None and examination.total_school_days is not None
        else summary.attendance_total_school_days
    )

    absent_days = summary.attendance_days_absent
    if (
        absent_days is None
        and total_days is not None
        and summary.attendance_days_present is not None
    ):
        absent_days = total_days - summary.attendance_days_present

    attendance_complete = total_days is not None and absent_days is not None
    affective = summary.affective_assessment or {}
    psychomotor = summary.psychomotor_assessment or {}
    affective_complete = all(
        str(affective.get(trait, '')).strip() in {'1', '2', '3', '4', '5'}
        for trait in AFFECTIVE_TRAITS
    )
    psychomotor_complete = all(
        str(psychomotor.get(trait, '')).strip() in {'1', '2', '3', '4', '5'}
        for trait in PSYCHOMOTOR_TRAITS
    )

    return (
        attendance_complete
        and affective_complete
        and psychomotor_complete
        and bool((summary.teacher_remarks or '').strip())
    )