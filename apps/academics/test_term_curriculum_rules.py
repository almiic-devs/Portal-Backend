"""Pure planning-rule tests; runnable without Django or a database."""
from unittest import TestCase
from .term_curriculum import curriculum_summary, required_for_track


def rule(**overrides):
    return {
        'is_offered': True, 'is_assessed': True, 'is_compulsory': False,
        'available_tracks': [], 'required_for_tracks': ['GENERAL'],
        'choice_group': '', 'choice_group_min_select': 0, 'choice_group_max_select': 1,
    } | overrides


class PlanningRulesTests(TestCase):
    def test_taught_only_and_excluded_subjects(self):
        rows = [
            rule(),
            rule(is_assessed=False),
            rule(is_offered=False, is_assessed=False),
        ]
        summary = curriculum_summary(rows, 1, {}, ['GENERAL'])
        self.assertEqual((summary['offered'], summary['assessed'], summary['not_assessed'], summary['excluded']), (2, 1, 1, 1))

    def test_track_scoped_compulsory_rules(self):
        self.assertTrue(required_for_track(rule(), 'GENERAL'))
        self.assertFalse(required_for_track(rule(), 'SCIENCE'))
        science = rule(available_tracks=['SCIENCE'], required_for_tracks=['SCIENCE'])
        self.assertTrue(required_for_track(science, 'SCIENCE'))
        self.assertFalse(required_for_track(science, 'GENERAL'))

    def test_group_maximum_limits_possible_choices(self):
        group = dict(choice_group='Language', choice_group_min_select=1, choice_group_max_select=1, required_for_tracks=[])
        summary = curriculum_summary([rule(**group), rule(**group)], 2, {}, ['GENERAL'])
        self.assertTrue(any('at most 1' in warning for warning in summary['warnings']))

    def test_track_minimum_and_no_assessed(self):
        summary = curriculum_summary([rule(is_assessed=False)], 1, {'GENERAL': 2}, ['GENERAL'])
        self.assertEqual(summary['by_track']['GENERAL']['minimum'], 2)
        self.assertEqual(len(summary['warnings']), 2)
