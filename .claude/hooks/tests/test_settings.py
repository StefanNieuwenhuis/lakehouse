"""Tests for the permission rules in .claude/settings.json (issue #15).

The deny rules are a prefix-match backstop for the PreToolUse hook (ADR-0005).
Stdlib unittest only, Python 3.9+.
"""

import json
import unittest

from hooktest import HOOKS_DIR

SETTINGS = HOOKS_DIR.parent / "settings.json"

REQUIRED_DENY = (
    "Read(**/.env*)",
    "Read(~/.config/sops/**)",
    "Read(~/.config/lakehouse/**)",
    # Host-side copy of the etcd encryption config during `minikube start` (#5).
    "Read(~/.minikube/files/**)",
    # The same copy when MINIKUBE_HOME moves the .minikube directory.
    "Read(**/.minikube/files/**)",
    "Bash(kubectl get secret*)",
    "Bash(kubectl describe secret*)",
    "Bash(sops -d*)",
)

# The allow rules as they were before #15; this PR must not change them.
EXPECTED_ALLOW = [
    "Bash(kubectl get:*)",
    "Bash(helm template:*)",
    "Bash(gh issue list:*)",
    "Bash(gh issue view:*)",
    "Bash(gh pr list:*)",
    "Bash(gh pr view:*)",
    "Bash(gh pr diff:*)",
    "Bash(gh pr checks:*)",
    "Bash(gh pr status:*)",
    "Bash(gh repo view:*)",
    "Bash(gh run list:*)",
    "Bash(gh run view:*)",
    "Bash(gh label list:*)",
]


class PermissionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.permissions = json.loads(SETTINGS.read_text())["permissions"]

    def test_deny_contains_every_secret_leak_rule(self):
        deny = self.permissions.get("deny", [])
        for rule in REQUIRED_DENY:
            with self.subTest(rule=rule):
                self.assertIn(rule, deny)

    def test_deny_has_no_duplicates(self):
        deny = self.permissions.get("deny", [])
        self.assertEqual(len(deny), len(set(deny)))

    def test_existing_allow_rules_are_unchanged(self):
        self.assertEqual(self.permissions["allow"], EXPECTED_ALLOW)


if __name__ == "__main__":
    unittest.main()
