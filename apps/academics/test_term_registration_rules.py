import unittest

from .term_registration_rules import (
    automatic_confirmation, selection_issues, suggested_selection,
)


def rule(subject, **changes):
    return {
        'subject': subject, 'subject_name': subject, 'is_offered': True,
        'is_assessed': True, 'is_compulsory': False, 'available_tracks': [],
        'required_for_tracks': [], 'choice_group': '',
        'choice_group_min_select': 0, 'choice_group_max_select': 1,
        **changes,
    }


class TermRegistrationRuleTests(unittest.TestCase):
    def test_general_inherits_compulsory_but_not_science(self):
        rules = [
            rule('Maths', is_compulsory=True),
            rule('Tech', available_tracks=['GENERAL'], required_for_tracks=['GENERAL']),
            rule('Physics', available_tracks=['SCIENCE'], required_for_tracks=['SCIENCE']),
            rule('History', is_offered=False, is_assessed=False),
        ]
        selected = suggested_selection(rules, 'GENERAL', ['Physics', 'History'])
        self.assertEqual(selected, ['Maths', 'Tech'])
        self.assertTrue(automatic_confirmation(rules, 'GENERAL', selected, 2, {}))

    def test_prior_elective_valid_carry_forward_but_manual_review(self):
        rules = [rule('Maths', is_compulsory=True), rule('French'), rule('Arabic')]
        selected = suggested_selection(rules, 'GENERAL', ['French'])
        self.assertEqual(selected, ['Maths', 'French'])
        self.assertFalse(automatic_confirmation(rules, 'GENERAL', selected, 2, {}))
        self.assertEqual(selection_issues(rules, 'GENERAL', selected, 2, {}), [])

    def test_conflicting_inherited_alternatives_are_not_arbitrarily_dropped(self):
        rules = [rule('English', is_compulsory=True)] + [
            rule(name, choice_group='Language', choice_group_min_select=1, choice_group_max_select=1)
            for name in ('French', 'Arabic')
        ]
        selected = suggested_selection(rules, 'GENERAL', ['French', 'Arabic'])
        self.assertEqual(selected, ['English', 'French', 'Arabic'])
        self.assertTrue(selection_issues(rules, 'GENERAL', selected, 2, {}))
        self.assertEqual(selection_issues(rules, 'GENERAL', ['English', 'Arabic'], 2, {}), [])

    def test_required_and_minimum_cannot_be_bypassed(self):
        rules = [rule('Maths', is_compulsory=True), rule('Biology')]
        self.assertTrue(selection_issues(rules, 'GENERAL', ['Biology'], 1, {}))
        self.assertTrue(selection_issues(rules, 'GENERAL', ['Maths'], 1, {'GENERAL': 2}))
        self.assertTrue(selection_issues(rules, 'GENERAL', ['Maths', 'Maths'], 1, {}))
        self.assertTrue(selection_issues(rules, 'GENERAL', ['Maths', 'Alien'], 1, {}))

    def test_taught_only_inherited_but_not_assessed(self):
        rules = [rule('Maths', is_compulsory=True), rule('Art', is_compulsory=True, is_assessed=False)]
        self.assertEqual(suggested_selection(rules, 'GENERAL', []), ['Maths', 'Art'])
        self.assertEqual(selection_issues(rules, 'GENERAL', ['Maths', 'Art'], 2, {}), [])
        self.assertTrue(selection_issues(rules[1:], 'GENERAL', ['Art'], 1, {}))

    def test_no_auto_choice_for_new_elective(self):
        rules = [rule('Maths', is_compulsory=True), rule('Art', choice_group='Electives', choice_group_min_select=1)]
        selected = suggested_selection(rules, 'GENERAL', [])
        self.assertEqual(selected, ['Maths'])
        self.assertTrue(selection_issues(rules, 'GENERAL', selected, 1, {}))
        self.assertFalse(automatic_confirmation(rules, 'GENERAL', selected, 1, {}))
