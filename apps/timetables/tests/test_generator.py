from datetime import time
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.timetables.services.generator import generate_schedule, validate_existing_entries


class TimetableGeneratorTests(SimpleTestCase):
    def make_periods(self, days=(1,), count=3):
        rows = []
        pk = 0
        for day in days:
            for number in range(1, count + 1):
                pk += 1
                start_hour = 7 + number
                rows.append(SimpleNamespace(
                    pk=pk,
                    day_of_week=day,
                    period_number=number,
                    start_time=time(start_hour, 0),
                    end_time=time(start_hour + 1, 0),
                    kind='LESSON',
                ))
        return rows

    def make_requirement(self, pk, staff_id, class_id, lessons=1, consecutive=1, arm_id=None):
        assignment = SimpleNamespace(
            staff_id=staff_id,
            class_obj_id=class_id,
            class_arm_id=arm_id,
            staff=f'Staff {staff_id}',
            class_obj=f'Class {class_id}',
            subject=f'Subject {pk}',
        )
        return SimpleNamespace(
            pk=pk,
            teacher_assignment=assignment,
            is_active=True,
            lessons_per_week=lessons,
            consecutive_periods=consecutive,
        )

    def test_generates_complete_schedule_without_teacher_or_class_conflicts(self):
        requirements = [
            self.make_requirement('r1', 1, 1, lessons=2),
            self.make_requirement('r2', 1, 2, lessons=2),
            self.make_requirement('r3', 2, 1, lessons=2, consecutive=2),
        ]
        result = generate_schedule(requirements=requirements, periods=self.make_periods((1, 2), 3), availability=[])
        self.assertTrue(result['ok'], result.get('reason'))
        self.assertEqual(result['requested_periods'], 6)
        self.assertEqual(result['scheduled_periods'], 6)
        teacher_slots = set()
        class_slots = set()
        for requirement, period in result['placements']:
            assignment = requirement.teacher_assignment
            self.assertNotIn((assignment.staff_id, period.pk), teacher_slots)
            self.assertNotIn((assignment.class_obj_id, assignment.class_arm_id, period.pk), class_slots)
            teacher_slots.add((assignment.staff_id, period.pk))
            class_slots.add((assignment.class_obj_id, assignment.class_arm_id, period.pk))

    def test_reports_when_teacher_has_insufficient_non_overlapping_slots(self):
        requirements = [
            self.make_requirement('r1', 1, 1),
            self.make_requirement('r2', 1, 2),
        ]
        result = generate_schedule(requirements=requirements, periods=self.make_periods((1,), 1), availability=[])
        self.assertFalse(result['ok'])
        self.assertIn('No complete conflict-free', result['reason'])

    def test_class_level_assignment_conflicts_with_its_arms(self):
        requirements = [
            self.make_requirement('r1', 1, 1, arm_id=None),
            self.make_requirement('r2', 2, 1, arm_id=10),
        ]
        result = generate_schedule(requirements=requirements, periods=self.make_periods((1,), 1), availability=[])
        self.assertFalse(result['ok'])

    def test_teacher_availability_restricts_day_and_time(self):
        requirement = self.make_requirement('r1', 1, 1)
        availability = [SimpleNamespace(
            staff_id=1, day_of_week=1, is_available=True,
            start_time=time(9, 0), end_time=time(10, 0),
        )]
        result = generate_schedule(
            requirements=[requirement],
            periods=self.make_periods((1,), 3),
            availability=availability,
        )
        self.assertTrue(result['ok'], result.get('reason'))
        self.assertEqual(result['placements'][0][1].period_number, 2)
    def test_existing_entry_validator_detects_teacher_and_class_conflicts(self):
        period = self.make_periods((1,), 1)[0]

        def entry(entry_id, staff_id, class_id, arm_id=None):
            requirement = self.make_requirement(entry_id, staff_id, class_id, arm_id=arm_id)
            return SimpleNamespace(pk=entry_id, period=period, requirement=requirement)

        teacher_conflict = validate_existing_entries([
            entry('e1', 1, 1),
            entry('e2', 1, 2),
        ])
        self.assertEqual(len(teacher_conflict), 1)

        class_conflict = validate_existing_entries([
            entry('e1', 1, 1),
            entry('e2', 2, 1, arm_id=20),
        ])
        self.assertEqual(len(class_conflict), 1)

        separate_arms = validate_existing_entries([
            entry('e1', 1, 1, arm_id=10),
            entry('e2', 2, 1, arm_id=20),
        ])
        self.assertEqual(separate_arms, [])

