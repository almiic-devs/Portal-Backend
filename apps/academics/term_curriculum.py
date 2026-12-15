"""Pure planning rules. This module has no side effects on live academics."""
TRACKS = ('GENERAL', 'SCIENCE', 'ARTS', 'COMMERCIAL')


def available_tracks(rule):
    return set(rule['available_tracks'] or TRACKS)


def required_for_track(rule, track):
    return track in available_tracks(rule) and (
        rule['is_compulsory'] or track in rule['required_for_tracks']
    )


def curriculum_summary(rows, minimum, minimum_by_track, relevant_tracks):
    """Summarise a proposed term and surface issues before future release."""
    offered = [row for row in rows if row['is_offered']]
    assessed = [row for row in offered if row['is_assessed']]
    warnings = []
    by_track = {}
    for track in relevant_tracks:
        applicable = [row for row in offered if track in available_tracks(row)]
        compulsory = [row for row in applicable if required_for_track(row, track)]
        min_count = minimum_by_track.get(track, minimum)
        groups = {}
        maximum_selectable = len([row for row in applicable if not row['choice_group']])
        for row in applicable:
            if row['choice_group']:
                groups.setdefault(row['choice_group'], []).append(row)
        for group, members in groups.items():
            limits = {(row['choice_group_min_select'], row['choice_group_max_select']) for row in members}
            if len(limits) != 1:
                warnings.append(f'{track.title()}: choice group "{group}" has inconsistent limits.')
            minimum_limit = max(pair[0] for pair in limits)
            maximum_limit = min(pair[1] for pair in limits)
            maximum_selectable += min(len(members), maximum_limit)
            if minimum_limit > len(members):
                warnings.append(f'{track.title()}: choice group "{group}" requires {minimum_limit} selections but only {len(members)} are available.')
        if maximum_selectable < min_count:
            warnings.append(f'{track.title()}: at most {maximum_selectable} subject(s) can be selected; the minimum is {min_count}.')
        if applicable and not any(row['is_assessed'] for row in applicable):
            warnings.append(f'{track.title()}: no offered subject is marked for assessment.')
        by_track[track] = {
            'offered': len(applicable),
            'compulsory': len(compulsory),
            'elective': len(applicable) - len(compulsory),
            'assessed': sum(row['is_assessed'] for row in applicable),
            'minimum': min_count,
        }
    return {
        'offered': len(offered),
        'assessed': len(assessed),
        'not_assessed': len(offered) - len(assessed),
        'excluded': len(rows) - len(offered),
        'by_track': by_track,
        'warnings': warnings,
    }
