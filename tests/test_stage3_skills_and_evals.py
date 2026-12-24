"""Integration tests for Stage 3 & 4: progressive SKILL.md loader, slash prompt templates, and 9-case golden eval runner."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

from pkm_agent.runtime.skills import PromptTemplateLoader, SkillLoader


_HAS_DOCS = all(
    importlib.util.find_spec(mod) is not None for mod in ("docx", "pptx", "pypdf", "reportlab")
)


class TestStage3SkillsAndEvals(unittest.IsolatedAsyncioTestCase):
    def test_skill_loader_catalog_and_on_demand_load(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        loader = SkillLoader(repo_root / "skills")
        names = {s.name for s in loader.list_skills()}
        self.assertEqual(names, {"curate_notes", "write_tech_doc"})

        catalog = loader.build_catalog_prompt()
        self.assertLess(len(catalog), 600)
        self.assertIn("curate_notes", catalog)
        self.assertIn("write_tech_doc", catalog)

        body, is_err = loader.load_skill("write_tech_doc")
        self.assertFalse(is_err)
        self.assertIn("严禁凭空编造", body)

        _, missing_err = loader.load_skill("nonexistent_skill")
        self.assertTrue(missing_err)

    def test_prompt_template_slash_command_expansion(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        prompts = PromptTemplateLoader(repo_root / "prompts")
        names = {t["name"] for t in prompts.list_templates()}
        self.assertEqual(names, {"/brief", "/curate", "/feishu-tidy"})

        expanded, cmd = prompts.expand("/brief 上下文工程")
        self.assertEqual(cmd, "brief")
        self.assertIn("write_tech_doc", expanded)
        self.assertIn("上下文工程", expanded)

        raw, cmd_none = prompts.expand("普通提问不是斜杠命令")
        self.assertIsNone(cmd_none)
        self.assertEqual(raw, "普通提问不是斜杠命令")

    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    async def test_eval_runner_golden_suite_demo_mode(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        runner_path = repo_root / "evals" / "runner.py"
        spec = importlib.util.spec_from_file_location("pkm_eval_runner", runner_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
            report = await mod.run_eval_suite(
                vault_dir=repo_root / "sample_vault",
                cases_file=repo_root / "evals" / "cases.json",
                skills_dir=repo_root / "skills",
                prompts_dir=repo_root / "prompts",
                demo=True,
            )
            self.assertEqual(report["total_cases"], 9)
            self.assertEqual(report["passed_cases"], 9)
            self.assertEqual(report["pass_rate"], 1.0)
            self.assertEqual(report["citation_hit_rate"], 1.0)
            self.assertEqual(report["skill_load_rate"], 1.0)
            self.assertEqual(report["export_success_rate"], 1.0)
        finally:
            sys.modules.pop(spec.name, None)


if __name__ == "__main__":
    unittest.main()
