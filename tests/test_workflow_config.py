"""Guard the exact Cloudflare secret references in both publishing workflows."""
from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WorkflowConfigTests(unittest.TestCase):
    def test_cloudflare_uses_provisioned_secret_names_in_both_workflows(self) -> None:
        # The configured repository secrets deliberately omit the O in Cloudflare.
        # Test references only: never access real secret values.
        for filename in ("deploy-site.yml", "daily-signal.yml"):
            with self.subTest(workflow=filename):
                workflow = (ROOT / ".github" / "workflows" / filename).read_text(encoding="utf-8")
                self.assertEqual(workflow.count("uses: cloudflare/wrangler-action@v3"), 1)
                self.assertEqual(
                    re.findall(r"^\s*apiToken:\s*\$\{\{\s*secrets\.([A-Z_]+)\s*\}\}\s*$", workflow, re.M),
                    ["CLUDFLARE_API_TOKEN"],
                )
                self.assertEqual(
                    re.findall(r"^\s*accountId:\s*\$\{\{\s*secrets\.([A-Z_]+)\s*\}\}\s*$", workflow, re.M),
                    ["CLUDFLARE_ACCOUNT_ID"],
                )
                self.assertNotRegex(workflow, r"secrets\.CLOUDFLARE_(?:API_TOKEN|ACCOUNT_ID)\b")


if __name__ == "__main__":
    unittest.main()
