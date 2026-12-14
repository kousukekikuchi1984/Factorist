import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = [
    "README.md",
    "AGENTS.md",
    "docs/task-index.md",
    "workspace/README.md",
    "docs/limited-trial-runbook.md",
]
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
SCRIPT_RE = re.compile(r"scripts/[A-Za-z0-9_./-]+")


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class DocsTest(unittest.TestCase):
    def test_readme_links_agents_and_task_index(self):
        readme = read("README.md")
        self.assertIn("(AGENTS.md)", readme)
        self.assertIn("(docs/task-index.md)", readme)

    def test_relative_links_resolve(self):
        for rel in DOCS:
            text = read(rel)
            for target in LINK_RE.findall(text):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path = target.split("#", 1)[0]
                if not path:
                    continue
                resolved = (ROOT / rel).parent / path
                self.assertTrue(
                    resolved.exists(), f"{rel}: broken relative link [{target}]"
                )

    def test_documented_scripts_exist(self):
        for rel in DOCS:
            for token in SCRIPT_RE.findall(read(rel)):
                token = token.rstrip(".,;:)")
                self.assertTrue((ROOT / token).exists(), f"{rel}: missing {token}")

    def test_agents_covers_clients_and_marks_unverified(self):
        agents = read("AGENTS.md")
        for client in ["Codex Local", "Codex Cloud", "Cursor", "Claude Code", "OpenCode"]:
            self.assertIn(client, agents)
        self.assertIn("unverified", agents.lower())

    def test_agents_covers_fetch_and_write_boundaries(self):
        agents = read("AGENTS.md")
        self.assertIn("--component", agents)
        self.assertIn("fetch_workspace.py", agents)
        lowered = agents.lower()
        self.assertIn("write boundar", lowered)
        self.assertIn("worktree", lowered)
        self.assertIn("separate clone", lowered)

    def test_runbook_covers_required_topics(self):
        runbook = read("docs/limited-trial-runbook.md").lower()
        for topic in [
            "ownership",
            "budget",
            "destination",
            "effective model",
            "billing account",
            "retention",
            "stop condition",
            "credential revocation",
            "reconciliation",
        ]:
            self.assertIn(topic, runbook, topic)

    def test_runbook_separates_simulated_from_open_and_authorizes_nothing(self):
        runbook = read("docs/limited-trial-runbook.md").lower()
        normalized = " ".join(runbook.split())
        self.assertIn("simulated results", normalized)
        self.assertIn("open questions", normalized)
        self.assertIn("does not authorize a trial", normalized)
        self.assertIn("synthetic", normalized)

    def test_no_personal_paths_or_secrets(self):
        for rel in DOCS:
            text = read(rel)
            self.assertNotIn("/Users/", text, rel)
            self.assertNotIn("PRIVATE KEY", text, rel)


if __name__ == "__main__":
    unittest.main()
