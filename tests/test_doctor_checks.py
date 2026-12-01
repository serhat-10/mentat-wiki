"""Doctor runs every check that does not need frontmatter fields on pages without frontmatter."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import cli, config, doctor
from mentat_wiki.vault import Vault

# Obviously fake, but shaped like the scanner's "API key" pattern.
FAKE_KEY = "sk-" + "FAKEfake0000notarealkey"


class DoctorBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "MENTAT_CONFIG": str(Path(self.tmp.name) / "config.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("MENTAT_VAULT", "MENTAT_CMD"):
            os.environ.pop(name, None)
        # Installer checks depend on the machine, not the vault; keep results deterministic.
        no_install = patch("mentat_wiki.installer.check_install", return_value=[])
        no_install.start()
        self.addCleanup(no_install.stop)
        self.root = Path(self.tmp.name) / "vault"
        self.v = Vault(self.root)
        self.v.scaffold()
        config.save({"vault": str(self.root)})

    def write_page(self, rel, text, index=True):
        path = self.root / "wiki" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if index:
            stem = Path(rel).stem
            with self.v.index.open("a", encoding="utf-8") as f:
                f.write(f"\n- [[{stem}]]: hand-written note\n")
        return path

    def errors(self):
        return [m for s, m in doctor.run(self.v) if s == "error"]

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()


class TestPageWithoutFrontmatter(DoctorBase):
    def test_reports_missing_frontmatter_privacy_and_broken_link(self):
        self.write_page("thoughts/loose-note.md",
                        f"# Loose note\n\nKey for my-app: {FAKE_KEY}\n\nSee [[missing-page]].\n")
        errs = self.errors()
        rel = "wiki/thoughts/loose-note.md"
        self.assertIn(f"{rel}: no frontmatter", errs)
        self.assertIn(f"{rel}: possible sensitive content (API key)", errs)
        self.assertIn(f"{rel}: broken link [[missing-page]]", errs)

    def test_reports_email_in_page_without_frontmatter(self):
        self.write_page("thoughts/contact.md", "# Contact\n\nWrite to someone@my-app-corp.net\n")
        errs = " ".join(self.errors())
        self.assertIn("wiki/thoughts/contact.md: possible sensitive content (email address)", errs)

    def test_size_and_index_checks_still_run(self):
        self.write_page("thoughts/long-note.md", "# Long\n\n" + "word " * 2000, index=False)
        issues = doctor.run(self.v)
        rel = "wiki/thoughts/long-note.md"
        self.assertIn(("error", f"{rel}: not listed in wiki/index.md"), issues)
        self.assertIn(("warn", f"{rel}: over ~1500 words, consider splitting"), issues)

    def test_field_checks_are_skipped(self):
        self.write_page("ideas/bare-idea.md", "# Bare idea\n\nJust text.\n")
        # Every finding for the page, at every severity: a wrong `missing summary` warning fails too.
        issues = [i for i in doctor.run(self.v) if i[1].startswith("wiki/ideas/bare-idea.md:")]
        self.assertEqual(issues, [("error", "wiki/ideas/bare-idea.md: no frontmatter")])

    def test_cli_exit_code_still_one(self):
        self.write_page("thoughts/loose-note.md", f"# Loose\n\n{FAKE_KEY}\n")
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("ERROR wiki/thoughts/loose-note.md: no frontmatter", out)
        self.assertIn("ERROR wiki/thoughts/loose-note.md: possible sensitive content (API key)", out)


class TestNormalVaultUnchanged(DoctorBase):
    def test_valid_pages_give_same_result(self):
        self.v.keep("idea", "Offline voice notes", "Record and transcribe locally",
                    "Links to [[caching-note]].", value=4, effort=2)
        self.v.keep("thought", "Caching note", "Why local caching helps for my-app")
        issues = doctor.run(self.v)
        # Before and after the fix: only the core/ budget line and the page count.
        self.assertEqual([i for i in issues if not i[1].startswith("core/ is ")],
                         [("info", "2 pages checked")])
        self.assertEqual([s for s, m in issues if m.startswith("core/ is ")], ["info"])
        self.assertEqual(self.run_cli("doctor")[0], 0)


if __name__ == "__main__":
    unittest.main()
