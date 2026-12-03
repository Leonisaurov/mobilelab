"""Helpers the end-to-end report leans on.

The lesson behind these: an accessibility tree is a snapshot, and the first
labeled node in it is usually a static title. Tapping that proves nothing.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.e2e import ref_candidates  # noqa: E402

TREE = {
    "role": "window",
    "children": [
        {"role": "staticText", "label": "MobileLab Demo", "ref": "@e1"},
        {"role": "button", "label": "INCREMENT", "ref": "@e2", "clickable": True},
        {"role": "button", "label": "NEXT SCREEN", "ref": "@e3", "clickable": True},
        {"role": "textField", "label": "Type here", "ref": "@e4", "text": "Type here"},
        {"role": "image", "ref": "@e5"},                    # no label: never a candidate
        {"role": "staticText", "label": "duplicate", "ref": "@e1"},
    ],
}


class RefCandidateTests(unittest.TestCase):
    def test_interactive_elements_come_first(self):
        order = [c["ref"] for c in ref_candidates(TREE)]
        self.assertEqual(order[:2], ["@e2", "@e3"])

    def test_static_labels_are_still_offered_as_fallbacks(self):
        refs = [c["ref"] for c in ref_candidates(TREE)]
        self.assertIn("@e1", refs)
        self.assertIn("@e4", refs)

    def test_unlabeled_nodes_are_skipped(self):
        self.assertNotIn("@e5", [c["ref"] for c in ref_candidates(TREE)])

    def test_duplicate_refs_appear_once(self):
        refs = [c["ref"] for c in ref_candidates(TREE)]
        self.assertEqual(len(refs), len(set(refs)))

    def test_limit_is_respected(self):
        self.assertEqual(len(ref_candidates(TREE, limit=2)), 2)

    def test_a_tree_with_no_labels_yields_nothing(self):
        self.assertEqual(ref_candidates({"role": "window", "children": []}), [])


if __name__ == "__main__":
    unittest.main()
