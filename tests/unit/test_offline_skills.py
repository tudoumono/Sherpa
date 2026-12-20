"""通信遮断した使い捨て環境での閉域キット検査。"""
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from scripts.offline import offline_skills, skill_samples
from scripts.lib import pkg_tool
from sherpa import codex_skills


class OfflineSkillsTest(unittest.TestCase):
    def test_deployed_references_and_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            run = offline_skills.deploy(Path(folder).resolve())
            offline_skills.reconcile(run)
            skills = run / ".agents/skills"
            names = {p.name for p in codex_skills.BASE_SKILLS_DIR.iterdir() if p.is_dir()}
            (skills / "investigate-spec/references/trace.md").unlink()
            with self.assertRaisesRegex(ValueError, "参照先"):
                offline_skills.check_files(skills, names)
            (run / ".agents/skill-index.md").chmod(0o644)
            with self.assertRaisesRegex(ValueError, "権限"):
                offline_skills.check_files(skills, names)

    def test_incomplete_office_output(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "sample.docx"
            with ZipFile(output, "w") as archive:
                archive.writestr("[Content_Types].xml", "<Types/>")
            with self.assertRaises(ValueError):
                skill_samples.inspect_file(output)

    def test_kit_checks_office_wheel_names(self):
        source = Path(__file__).resolve().parents[2]
        pins = pkg_tool.constraint_pins(source / "constraints.txt")
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            (kit / "wheels").mkdir()
            (kit / "wheels" / f"python_docx-{pins['python-docx']}-py3-none-any.whl").touch()
            with self.assertRaises(SystemExit) as error:
                pkg_tool.check_analysis_kit(source, kit, {})
            self.assertNotIn("python-docx", str(error.exception))
            for missing in ("openpyxl", "python-pptx", "pandas", "fonts-noto-cjk", "iproute2"):
                self.assertIn(missing, str(error.exception))
