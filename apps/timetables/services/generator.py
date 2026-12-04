"""Constraint-based timetable generation without an external solver dependency.

Hard constraints:
- A teacher cannot teach two classes in the same period.
- A class/class arm cannot receive two lessons in the same period. A class-level
  assignment (no arm) conflicts with every arm of that class.
- Only lesson periods can be scheduled.
- Consecutive blocks must occupy adjacent lesson periods with no intervening gap.
- Teacher availability windows are enforced using the semantics documented in
  the Phase 2 patch.

Soft objectives:
- Spread each requirement across different days where possible.
- Balance the daily lesson load of classes and teachers.
"""
from collections import defaultdict
from dataclasses import dataclass
from time import monotonic


@dataclass(frozen=True)
class Candidate:
    day: int
    periods: tuple
    index: int


@dataclass(frozen=True)
class LessonBlock:
    requirement: object
    size: int
    candidates: tuple
    sequence: int


def _overlaps(start_a, end_a, start_b, end_b):
    return start_a < end_b and end_a > start_b


def _availability_allows(staff_id, period, availability_by_staff_day):
    records = availability_by_staff_day.get((staff_id, period.day_of_week), ())
    if not records:
        return True
    allowed = [row for row in records if row.is_available]
    blocked = [row for row in records if not row.is_available]
    if allowed and not any(row.start_time <= period.start_time and row.end_time >= period.end_time for row in allowed):
        return False
    if any(_overlaps(row.start_time, row.end_time, period.start_time, period.end_time) for row in blocked):
        return False
    return True


def _build_day_candidates(periods, block_size, staff_id, availability_by_staff_day):
    """Return every legal contiguous block for one weekday."""
    if len(periods) < block_size:
        return []
    result = []
    for start in range(0, len(periods) - block_size + 1):
        block = periods[start:start + block_size]
        contiguous = True
        for previous, current in zip(block, block[1:]):
            if current.period_number != previous.period_number + 1 or previous.end_time != current.start_time:
                contiguous = False
                break
        if not contiguous:
            continue
        if all(_availability_allows(staff_id, period, availability_by_staff_day) for period in block):
            result.append(tuple(block))
    return result


def _class_conflicts(existing, proposed):
    """A class-level slot conflicts with every arm; equal arms also conflict."""
    existing_class, existing_arm = existing
    proposed_class, proposed_arm = proposed
    return existing_class == proposed_class and (existing_arm is None or proposed_arm is None or existing_arm == proposed_arm)


def generate_schedule(*, requirements, periods, availability, reserved_entries=(), max_search_nodes=50000, time_limit_seconds=8):
    """Solve all active lesson requirements and return placements or diagnostics.

    `lessons_per_week` is interpreted as the number of lesson periods per week.
    `consecutive_periods` groups those periods into blocks (e.g. 5 periods with
    a block size of 2 becomes 2 + 2 + 1).
    """
    started = monotonic()
    lesson_periods = [p for p in periods if p.kind == 'LESSON']
    if not lesson_periods:
        return {'ok': False, 'reason': 'No lesson periods are configured.', 'diagnostics': []}

    by_day = defaultdict(list)
    for period in lesson_periods:
        by_day[period.day_of_week].append(period)
    for day in by_day:
        by_day[day].sort(key=lambda row: (row.period_number, row.start_time))

    availability_by_staff_day = defaultdict(list)
    for row in availability:
        availability_by_staff_day[(row.staff_id, row.day_of_week)].append(row)

    blocks = []
    requirement_diagnostics = []
    requested_periods = 0
    for requirement in requirements:
        assignment = requirement.teacher_assignment
        if not requirement.is_active:
            continue
        requested_periods += requirement.lessons_per_week
        remaining = requirement.lessons_per_week
        sequence = 0
        sizes = []
        while remaining >= requirement.consecutive_periods:
            sizes.append(requirement.consecutive_periods)
            remaining -= requirement.consecutive_periods
        sizes.extend([1] * remaining)
        for size in sizes:
            candidates = []
            for day, day_periods in by_day.items():
                for candidate_periods in _build_day_candidates(
                    day_periods, size, assignment.staff_id, availability_by_staff_day
                ):
                    candidates.append(Candidate(day=day, periods=candidate_periods, index=len(candidates)))
            if not candidates:
                requirement_diagnostics.append({
                    'requirement_id': str(requirement.pk),
                    'teacher': str(assignment.staff),
                    'class': str(assignment.class_obj),
                    'subject': str(assignment.subject),
                    'required_block_size': size,
                    'message': 'No valid period block is available for this lesson requirement. Check configured periods, consecutive-period settings and teacher availability.',
                })
            blocks.append(LessonBlock(requirement, size, tuple(candidates), sequence))
            sequence += 1

    if requirement_diagnostics:
        return {
            'ok': False,
            'reason': 'Some lesson requirements have no valid period placement.',
            'diagnostics': requirement_diagnostics,
            'requested_periods': requested_periods,
            'available_lesson_periods': len(lesson_periods),
        }

    if len(blocks) > 800:
        return {
            'ok': False,
            'reason': 'This timetable contains too many lesson blocks for one generation pass. Review weekly lesson counts and generate in a smaller scope.',
            'diagnostics': [],
            'requested_periods': requested_periods,
            'available_lesson_periods': len(lesson_periods),
            'search_limited': True,
        }

    # Most-constrained requirements are attempted first. Larger blocks win ties.
    blocks.sort(key=lambda block: (len(block.candidates), -block.size, -block.requirement.lessons_per_week, str(block.requirement.pk), block.sequence))

    teacher_occupied = defaultdict(set)  # period id -> staff ids
    class_occupied = defaultdict(list)   # period id -> (class id, arm id)
    requirement_day_count = defaultdict(int)
    class_day_count = defaultdict(int)
    teacher_day_count = defaultdict(int)

    # Existing placements outside a selective-regeneration scope are immutable
    # reservations. They seed the occupancy maps so regenerated lessons cannot
    # collide with lessons the administrator chose to keep.
    for entry in reserved_entries:
        assignment = entry.requirement.teacher_assignment
        period = entry.period
        class_key = (assignment.class_obj_id, assignment.class_arm_id)
        teacher_occupied[period.pk].add(assignment.staff_id)
        class_occupied[period.pk].append(class_key)
        class_day_count[(assignment.class_obj_id, assignment.class_arm_id, period.day_of_week)] += 1
        teacher_day_count[(assignment.staff_id, period.day_of_week)] += 1

    selected = {}
    last_candidate = {}
    nodes = 0
    timed_out = False

    def candidate_is_valid(block, candidate):
        assignment = block.requirement.teacher_assignment
        class_key = (assignment.class_obj_id, assignment.class_arm_id)
        for period in candidate.periods:
            pid = period.pk
            if assignment.staff_id in teacher_occupied[pid]:
                return False
            if any(_class_conflicts(existing, class_key) for existing in class_occupied[pid]):
                return False
        return True

    def candidate_score(block, candidate):
        assignment = block.requirement.teacher_assignment
        req_count = requirement_day_count[(block.requirement.pk, candidate.day)]
        class_count = class_day_count[(assignment.class_obj_id, assignment.class_arm_id, candidate.day)]
        teacher_count = teacher_day_count[(assignment.staff_id, candidate.day)]
        # Prefer spreading one subject, then balancing the class and teacher day.
        return req_count * 40 + class_count * 6 + teacher_count * 3 + candidate.day * 0.01 + candidate.periods[0].period_number * 0.001

    def place(block, candidate):
        assignment = block.requirement.teacher_assignment
        class_key = (assignment.class_obj_id, assignment.class_arm_id)
        for period in candidate.periods:
            teacher_occupied[period.pk].add(assignment.staff_id)
            class_occupied[period.pk].append(class_key)
        requirement_day_count[(block.requirement.pk, candidate.day)] += 1
        class_day_count[(assignment.class_obj_id, assignment.class_arm_id, candidate.day)] += block.size
        teacher_day_count[(assignment.staff_id, candidate.day)] += block.size

    def unplace(block, candidate):
        assignment = block.requirement.teacher_assignment
        class_key = (assignment.class_obj_id, assignment.class_arm_id)
        for period in candidate.periods:
            teacher_occupied[period.pk].remove(assignment.staff_id)
            class_occupied[period.pk].remove(class_key)
        requirement_day_count[(block.requirement.pk, candidate.day)] -= 1
        class_day_count[(assignment.class_obj_id, assignment.class_arm_id, candidate.day)] -= block.size
        teacher_day_count[(assignment.staff_id, candidate.day)] -= block.size

    def search(index):
        nonlocal nodes, timed_out
        if index >= len(blocks):
            return True
        if nodes >= max_search_nodes or monotonic() - started > time_limit_seconds:
            timed_out = True
            return False
        block = blocks[index]
        symmetry_key = (block.requirement.pk, block.size)
        minimum_index = last_candidate.get(symmetry_key, -1)
        viable = [candidate for candidate in block.candidates if candidate.index > minimum_index and candidate_is_valid(block, candidate)]
        viable.sort(key=lambda candidate: candidate_score(block, candidate))
        for candidate in viable:
            nodes += 1
            previous = last_candidate.get(symmetry_key)
            last_candidate[symmetry_key] = candidate.index
            selected[index] = candidate
            place(block, candidate)
            if search(index + 1):
                return True
            unplace(block, candidate)
            selected.pop(index, None)
            if previous is None:
                last_candidate.pop(symmetry_key, None)
            else:
                last_candidate[symmetry_key] = previous
            if timed_out:
                return False
        return False

    solved = search(0)
    if not solved:
        if timed_out:
            reason = 'The scheduling search reached its safety limit before finding a complete timetable. Simplify the constraints or generate again.'
        else:
            reason = 'No complete conflict-free timetable satisfies all configured lesson requirements.'
        return {
            'ok': False,
            'reason': reason,
            'diagnostics': [],
            'requested_periods': requested_periods,
            'available_lesson_periods': len(lesson_periods),
            'search_nodes': nodes,
            'search_limited': timed_out,
            'elapsed_seconds': round(monotonic() - started, 3),
        }

    placements = []
    for index, candidate in selected.items():
        block = blocks[index]
        for period in candidate.periods:
            placements.append((block.requirement, period))
    placements.sort(key=lambda pair: (pair[1].day_of_week, pair[1].period_number, str(pair[0].pk)))
    return {
        'ok': True,
        'placements': placements,
        'requested_periods': requested_periods,
        'available_lesson_periods': len(lesson_periods),
        'scheduled_periods': len(placements),
        'search_nodes': nodes,
        'elapsed_seconds': round(monotonic() - started, 3),
    }


def validate_existing_entries(entries):
    """Return hard-constraint conflicts in an existing timetable entry set."""
    by_period_teacher = defaultdict(list)
    by_period_class = defaultdict(list)
    conflicts = []
    for entry in entries:
        assignment = entry.requirement.teacher_assignment
        period = entry.period
        class_key = (assignment.class_obj_id, assignment.class_arm_id)
        for other in by_period_teacher[period.pk]:
            if other[0] == assignment.staff_id:
                conflicts.append({
                    'period_id': str(period.pk),
                    'message': f'{assignment.staff} is scheduled for more than one class in the same period.',
                })
                break
        for other_class in by_period_class[period.pk]:
            if _class_conflicts(other_class, class_key):
                conflicts.append({
                    'period_id': str(period.pk),
                    'message': f'{assignment.class_obj} is scheduled for more than one lesson in the same period.',
                })
                break
        by_period_teacher[period.pk].append((assignment.staff_id, entry.pk))
        by_period_class[period.pk].append(class_key)
    return conflicts
