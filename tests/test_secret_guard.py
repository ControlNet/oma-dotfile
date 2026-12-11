import importlib.util
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from support import TestCase


SCANNER = Path(__file__).resolve().parents[1] / "skills" / "secret-guard" / "scripts" / "scan_secrets.py"
SPEC = importlib.util.spec_from_file_location("scan_secrets", SCANNER)
assert SPEC is not None and SPEC.loader is not None
scanner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scanner)
# Test-only fake credential; it matches the "Password Assignment" pattern and nothing real.
FAKE_SECRET_LINE = 'password = "test-only-fake-password"\n'


class StagedScanTests(TestCase):
    def setUp(self) -> None:
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "-q")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def stage(self, name: str, content: str) -> Path:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        return path

    def scan_staged(self, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCANNER), "staged"],
            cwd=cwd or self.repo, capture_output=True, text=True, timeout=60,
            env={**os.environ, "TERM": "dumb"},
        )

    def test_secret_staged_then_cleaned_in_working_tree_is_found(self) -> None:
        # Given a secret staged, then removed from the working copy without restaging.
        path = self.stage("config.txt", FAKE_SECRET_LINE)
        path.write_text("password = None\n", encoding="utf-8")
        # Then the scan reports what will be committed.
        result = self.scan_staged()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Password Assignment", result.stdout)

    def test_secret_staged_then_deleted_from_working_tree_is_found(self) -> None:
        self.stage("config.txt", FAKE_SECRET_LINE).unlink()
        result = self.scan_staged()
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_secret_cleaned_before_staging_is_not_reported(self) -> None:
        # Given a working copy that still holds the secret but an index that does not.
        path = self.stage("config.txt", "password = None\n")
        path.write_text(FAKE_SECRET_LINE, encoding="utf-8")
        result = self.scan_staged()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_scan_from_a_subdirectory_and_unusual_names(self) -> None:
        # Given secrets in a nested file and in a name Git would quote without -z.
        self.stage("pkg/settings.txt", FAKE_SECRET_LINE)
        self.stage("café notes.txt", FAKE_SECRET_LINE)
        # When scanning from a subdirectory.
        result = self.scan_staged(cwd=self.repo / "pkg")
        # Then both files are read from the index.
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("pkg/settings.txt", result.stdout)
        self.assertIn("café notes.txt", result.stdout)

    def test_staged_binary_blob_is_skipped(self) -> None:
        self.stage("blob.bin", "\x00" + FAKE_SECRET_LINE)
        result = self.scan_staged()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_staged_allowlist_pragma_skips_content_but_not_filename(self) -> None:
        allowlisted = FAKE_SECRET_LINE.rstrip("\n") + "  # pragma: allowlist secret\n"
        self.stage("config.txt", allowlisted)
        result = self.scan_staged()
        self.assertEqual(result.returncode, 0, result.stdout)

        self.stage(".env", allowlisted)
        result = self.scan_staged()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Sensitive files detected", result.stdout)
        self.assertIn(".env", result.stdout)
        self.assertNotIn("Password Assignment", result.stdout)


def fake(prefix: str, body: str, repeat: int) -> str:
    """A test-only, non-functional token of a provider's shape, assembled at run time so no
    token-shaped literal sits in the repo (GitHub push protection rejects those)."""
    return prefix + body * repeat


class ContentPatternTests(TestCase):
    """Lines a scan must flag or pass; all values are fake and assembled at run time."""

    def labels(self, text: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "sample.txt").write_text(text, encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCANNER), "path", tmp], capture_output=True,
                                    text=True, timeout=60, env={**os.environ, "TERM": "dumb"})
        return result.stdout

    def test_assignments_are_found_in_any_case_and_without_quotes(self) -> None:
        value = fake("", "Zq7x", 6)
        b64_padded = fake("", "Zq7x", 3) + "ab=="
        for line in (f'OPENAI_API_KEY = "{value}"', f"export GOTIFY_TOKEN={value}",
                     f"api_key: {value}", f"[settings]\napi_key = {value}", f'DB_PASSWORD="{value}"',
                     f"API_KEY={b64_padded}"):
            with self.subTest(line=line):
                self.assertRegex(self.labels(line + "\n"), r"\[(Secret|Password) Assignment\]")

    def test_provider_tokens_are_found(self) -> None:
        discord_24 = fake("M", "TIz", 7) + "Ab." + fake("", "GhI", 2) + "." + fake("", "Ab3", 9)
        discord_26 = fake("M", "TIz", 8) + "A." + fake("", "GhI", 2) + "." + fake("", "Ab3", 12) + "xy"
        discord_o = fake("O", "TIz", 7) + "Ab." + fake("", "GhI", 2) + "." + fake("", "Ab3", 9)
        jwt = fake("eyJ", "Ab3d", 3) + "." + fake("", "Cd4e", 3) + "." + fake("", "Ef5g", 3)
        telegram = fake("1234", "5", 5) + ":AA" + fake("", "Ab3", 11)
        for label, line in (
            ("Notion Token", f"value {fake('ntn' + '_', 'Ab3d', 12)}"),
            ("Hugging Face Token", f"value {fake('hf' + '_', 'Ab3d', 9)}"),
            ("WakaTime API Key", f"value {'waka' + '_' + '0a1b2c3d-0a1b-4c5d-8e9f-0a1b2c3d4e5f'}"),
            ("OpenAI API Key (service account)", f"value {fake('sk' + '-svcacct-', 'Ab3d', 12)}"),
            ("Discord Bot Token", f"token={discord_24}"),
            ("Discord Bot Token", f'"{discord_26}"'),
            ("Discord Bot Token", f"Bot {discord_o}"),
            ("JWT Token", f"Bearer {jwt}"),
            ("Telegram Bot Token", f"token={telegram}"),
            ("Telegram Bot Token", f"https://api.telegram.org/bot{telegram}/getMe"),
        ):
            with self.subTest(label=label, line=line):
                self.assertIn(f"[{label}]", self.labels(f"{line}\n"))

    def test_content_patterns_finish_quickly_on_long_lines(self) -> None:
        rng = random.Random(42)
        alnum = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        max_len = 1_000_000
        full_lines = {
            "alnum": "".join(rng.choices(alnum, k=max_len)),
            "hex": "".join(rng.choices("0123456789abcdef", k=max_len)),
            "base64": "".join(rng.choices(alnum + "+/", k=max_len)),
            "base64url": "".join(rng.choices(alnum + "-_", k=max_len)),
            "dotted": ("a.b.c." * (max_len // 6 + 1))[:max_len],
            "eyJ": ("eyJ" * (max_len // 3 + 1))[:max_len],
            "digits": "".join(rng.choices("0123456789", k=max_len)),
            "assignments": ("pwd=token=" * (max_len // 10 + 1))[:max_len],
        }
        # Pre-screen at 50k so a quadratic regression fails in seconds rather than timing out CI,
        # then verify every pattern stays fast on a full 1,000,000-character line of each kind.
        for length, limit in ((50_000, 0.5), (max_len, 5.0)):
            for kind, full in full_lines.items():
                line = full[:length]
                for label, pat in scanner._COMPILED_CONTENT:
                    start = time.perf_counter()
                    for hits, _ in enumerate(pat.finditer(line), 1):
                        if hits >= 5:
                            break
                    elapsed = time.perf_counter() - start
                    self.assertLess(
                        elapsed,
                        limit,
                        f"{label!r} took {elapsed:.2f}s on {length:,} chars of {kind}",
                    )

    def test_output_survives_a_legacy_code_page(self) -> None:
        # Windows encodes piped output as cp1252, which has no ▸ or ✓.
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "sample.txt").write_text(FAKE_SECRET_LINE, encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCANNER), "path", tmp], capture_output=True,
                                    timeout=60, env={**os.environ, "TERM": "dumb", "PYTHONIOENCODING": "cp1252"})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"[Password Assignment]", result.stdout)

    def test_names_references_and_counts_are_not_secrets(self) -> None:
        for line in ("password = None", "max_tokens: 128000000000000000", "api_key = settings.API_KEY_NAME",
                     'token = "${GITHUB_TOKEN}"', "token_count = 1234567890123456",
                     "uuid " + fake("ASK", "0a1b2c3d", 4)):
            with self.subTest(line=line):
                self.assertIn("No secrets detected", self.labels(line + "\n"))

    def test_allowlist_pragma_skips_marked_content_lines_only(self) -> None:
        marked_py = FAKE_SECRET_LINE.rstrip("\n") + "  # pragma: allowlist secret\n"
        marked_js = f"const t = '{fake('ghp' + '_', 'Ab3d', 9)}'; // pragma: allowlist secret: test fixture\n"
        self.assertIn("No secrets detected", self.labels(marked_py + marked_js))

        mixed = marked_py + FAKE_SECRET_LINE + marked_js
        out = self.labels(mixed)
        self.assertIn("L2: [Password Assignment]", out)
        self.assertNotIn("L1:", out)
        self.assertNotIn("L3:", out)

        # Allowlisted lines do not count toward the per-pattern hit cap.
        out = self.labels(marked_py * 5 + FAKE_SECRET_LINE)
        self.assertIn("L6: [Password Assignment]", out)

    def test_allowlist_pragma_does_not_skip_sensitive_filenames(self) -> None:
        marked = FAKE_SECRET_LINE.rstrip("\n") + "  # pragma: allowlist secret\n"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text(marked, encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCANNER), "path", tmp], capture_output=True,
                                    text=True, timeout=60, env={**os.environ, "TERM": "dumb"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Sensitive files detected", result.stdout)
        self.assertNotIn("Password Assignment", result.stdout)


if __name__ == "__main__":
    unittest.main()
