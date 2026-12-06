"""Exercise the executable converter using fake credentials only."""
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/kubernetes/env-to-secrets.sh"


class SecretConversionTests(unittest.TestCase):
    def setUp(self):
        work = ROOT / "build/test-env-secrets"
        work.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)
        self.output = self.work / "secrets.yaml"

    def env(self, name, content):
        path = self.work / name
        path.write_bytes(content.encode())
        return path

    def run_converter(self, *files, extra=()):
        return subprocess.run([str(SCRIPT), "--output", str(self.output), *extra,
                               *map(str, files)], cwd=self.work, text=True, capture_output=True)

    def documents(self):
        documents = []
        for document in self.output.read_text().split("---\n"):
            result = {"values": {}}
            values = False
            for line in document.splitlines():
                if line.startswith("  name: "):
                    result["name"] = line.split(": ", 1)[1]
                elif line.startswith("  namespace: "):
                    result["namespace"] = line.split(": ", 1)[1]
                elif line == "stringData:":
                    values = True
                elif values:
                    key, value = line.strip().split(": ", 1)
                    result["values"][key] = json.loads(value)
            documents.append(result)
        return documents

    def test_merge_quotes_and_key_filtering(self):
        first = self.env("first.env", "# comment\r\nexport ADMIN_TOKEN=old\r\n"
                         "BOT_CONTROL_TOKEN='service # token' # comment\r\n"
                         "RELAY_ENROLLMENT_PASSWORD='enroll test'\r\n"
                         "DISCORD_APPLICATION_ID=123456\r\n"
                         "DISCORD_GUILD_ID=987654321\r\n"
                         f"DISCORD_PUBLIC_KEY={'ab' * 32}\r\n"
                         "DISCORD_BOT_TOKEN=fixture-bot-token\r\nPUBLIC_URL=https://example.com\r\n")
        second = self.env("second.env", 'ADMIN_TOKEN="quoted \\"token\\" \\\\value\\nline"\n')
        result = self.run_converter(first, second, extra=("--namespace", "gameroom-eu"))
        self.assertEqual(result.returncode, 0, result.stderr)
        server, discord = self.documents()
        self.assertEqual(server, {"name": "gameroom-server-secrets", "namespace": "gameroom-eu",
                         "values": {"ADMIN_TOKEN": 'quoted "token" \\value\nline',
                                    "BOT_CONTROL_TOKEN": "service # token"}})
        self.assertEqual(discord["name"], "gameroom-discord")
        self.assertEqual(discord["values"], {
            "DISCORD_APPLICATION_ID": "123456", "DISCORD_PUBLIC_KEY": "ab" * 32,
            "DISCORD_GUILD_ID": "987654321", "DISCORD_BOT_TOKEN": "fixture-bot-token",
        })
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertNotIn("fixture-bot-token", result.stdout + result.stderr)
        self.assertNotIn("RELAY_ENROLLMENT_PASSWORD", self.output.read_text())
        self.assertNotIn("quoted", result.stdout + result.stderr)

    def test_discord_guild_list_takes_precedence(self):
        source = self.env("guilds.env", "ADMIN_TOKEN=test-token\nDISCORD_APPLICATION_ID=123\n"
                          f"DISCORD_PUBLIC_KEY={'ab' * 32}\n"
                          'DISCORD_GUILD_ID=456\nDISCORD_GUILD_IDS="789, 1011"\n')
        result = self.run_converter(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.documents()[1]["values"], {
            "DISCORD_APPLICATION_ID": "123", "DISCORD_PUBLIC_KEY": "ab" * 32,
            "DISCORD_GUILD_IDS": "789, 1011",
        })
        source.write_text(source.read_text().replace("789, 1011", "789,"))
        result = self.run_converter(source)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.documents()[1]["values"]["DISCORD_GUILD_IDS"], "789, 1011")

    def test_assignments_are_literal_and_filename_is_not_an_awk_assignment(self):
        self.env("credentials=file.env", "ADMIN_TOKEN=$(touch executed)\n")
        result = self.run_converter("credentials=file.env")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.documents()[0]["values"], {"ADMIN_TOKEN": "$(touch executed)"})
        self.assertFalse((self.work / "executed").exists())

    def test_invalid_input_preserves_existing_output_and_reports_no_values(self):
        for content in ("ADMIN_TOKEN=\n", "ADMIN_TOKEN=old\nADMIN_TOKEN=\n",
                        "ADMIN_TOKEN=private-value\nDISCORD_APPLICATION_ID=123\n",
                        "ADMIN_TOKEN=private-value\nDISCORD_PUBLIC_KEY=invalid\n",
                        "ADMIN_TOKEN=private\x00value\n", "ADMIN_TOKEN=private\x01value\n",
                        'ADMIN_TOKEN="private-value\n'):
            with self.subTest(content=content):
                self.output.write_text("previous output")
                result = self.run_converter(self.env("bad.env", content))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.output.read_text(), "previous output")
                self.assertNotIn("private-value", result.stdout + result.stderr)
                self.assertEqual(list(self.work.glob(".gameroom-secrets.*")), [])

    def test_invalid_namespace_and_output_input_collision(self):
        source = self.env("source.env", "ADMIN_TOKEN=test-token\n")
        result = self.run_converter(source, extra=("--namespace", "Invalid Namespace"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        result = subprocess.run([str(SCRIPT), "--output", str(source), str(source)],
                                text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(source.read_text(), "ADMIN_TOKEN=test-token\n")
        result = subprocess.run([str(SCRIPT), "--output", str(self.work), str(source)],
                                text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.output.symlink_to(source)
        result = self.run_converter(source)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.output.is_symlink())
        self.assertEqual(source.read_text(), "ADMIN_TOKEN=test-token\n")


if __name__ == "__main__":
    unittest.main()
