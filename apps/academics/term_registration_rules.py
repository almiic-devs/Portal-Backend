"""Pure, deterministic term registration preparation rules."""
from .term_curriculum import TRACKS, available_tracks, required_for_track


def eligible_rules(rules, track):
    return [
        row for row in rules
        if row['is_offered'] and track in TRACKS and track in available_tracks(row)
    ]


def suggested_selection(rules, track, previous_subjects):
    """Automatically add compulsory subjects, carry only eligible former choices.

    Do not silently choose alternatives or trim over-selected choice groups:
    the administrator reviews any inherited elective conflicts.
    """
    previous = set(previous_subjects)
    return [
        row['subject'] for row in eligible_rules(rules, track)
        if required_for_track(row, track) or row['subject'] in previous
    ]


def selection_issues(rules, track, selected_subjects, minimum, overrides):
    eligible = eligible_rules(rules, track)
    by_id = {row['subject']: row for row in eligible}
    selected = set(selected_subjects)
    issues = []
    if track not in TRACKS:
        return ['Invalid academic track.']
    if len(selected) != len(selected_subjects):
        issues.append('Duplicate subject selection.')
    if selected - set(by_id):
        issues.append('One or more selected subjects are not available for this track.')
    required = {row['subject'] for row in eligible if required_for_track(row, track)}
    if required - selected:
        names = [row['subject_name'] for row in eligible if row['subject'] in required - selected]
        issues.append('Missing compulsory subjects: ' + ', '.join(names) + '.')
    eligible_selected = selected & set(by_id)
    target = overrides.get(track, minimum)
    if len(eligible_selected) < target:
        issues.append(f'Select at least {target} subjects ({len(eligible_selected)} selected).')
    groups = {}
    for row in eligible:
        if row['choice_group']:
            groups.setdefault(row['choice_group'], []).append(row)
    for name, members in groups.items():
        limits = {(r['choice_group_min_select'], r['choice_group_max_select']) for r in members}
        if len(limits) != 1:
            issues.append(f'{name}: inconsistent choice limits.')
            continue
        low, high = next(iter(limits))
        count = sum(r['subject'] in eligible_selected for r in members)
        if not low <= count <= high:
            issues.append(f'{name}: select {low}–{high} ({count} selected).')
    if not any(by_id[subject]['is_assessed'] for subject in eligible_selected):
        issues.append('Select at least one assessed subject.')
    return issues


def automatic_confirmation(rules, track, selected, minimum, overrides):
    """Only compulsory-only, valid combinations are automatically confirmed."""
    eligible = eligible_rules(rules, track)
    return (
        bool(eligible)
        and all(required_for_track(row, track) for row in eligible)
        and not selection_issues(rules, track, selected, minimum, overrides)
    )
