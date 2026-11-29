"""Tests for multi-client Skill installation via setup_skills."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from video2agent.setup import setup_skills


class SetupSkillsTests(unittest.TestCase):
    def test_setup_individual_and_all_targets_in_temp_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()

            res_ag = setup_skills("antigravity", home_dir=fake_home)
            self.assertTrue(res_ag["ok"])
            ag_skill = fake_home / ".gemini" / "config" / "skills" / "video2agent" / "SKILL.md"
            self.assertTrue(ag_skill.is_file())
            self.assertIn("video_ingest", ag_skill.read_text(encoding="utf-8"))

            res_all = setup_skills("all", home_dir=fake_home)
            self.assertTrue(res_all["ok"])
            dsh_skill = fake_home / ".dsh" / "skills" / "video2agent" / "SKILL.md"
            codex_skill = fake_home / ".codex" / "skills" / "video2agent" / "SKILL.md"
            claude_skill = fake_home / ".claude" / "skills" / "video2agent" / "SKILL.md"
            for p in (dsh_skill, ag_skill, codex_skill, claude_skill):
                self.assertTrue(p.is_file(), f"missing skill: {p}")
            self.assertIn("# Video2Agent", dsh_skill.read_text(encoding="utf-8"))
            self.assertIn("video_discover", codex_skill.read_text(encoding="utf-8"))
            self.assertIn("video_settings", claude_skill.read_text(encoding="utf-8"))

    def test_project_scoped_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "proj"
            cwd.mkdir()
            setup_skills("codex", project=True, cwd=cwd)
            setup_skills("claude", project=True, cwd=cwd)
            self.assertTrue((cwd / ".agents" / "skills" / "video2agent" / "SKILL.md").is_file())
            self.assertTrue((cwd / ".claude" / "skills" / "video2agent" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
