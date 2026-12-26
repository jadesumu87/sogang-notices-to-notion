import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
sys.path.insert(0, str(ROOT / "scripts"))

import settings


def read_unit(name):
    values = {}
    for line in (DEPLOY / name).read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.startswith("#"):
            values.setdefault(key, []).append(value)
    return values


class DeployFileTests(unittest.TestCase):
    def test_shell_scripts_have_valid_syntax(self):
        for name in ("install.sh", "run.sh"):
            with self.subTest(name=name):
                completed = subprocess.run(
                    ["bash", "-n", str(DEPLOY / name)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_service_runs_installed_program_without_admin_rights(self):
        service = read_unit("sogang-notices.service")
        installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
        user = service["User"][0]

        self.assertNotIn(user, {"", "root"})
        self.assertIn(f"readonly SERVICE_USER={user}\n", installer)
        self.assertEqual(service["Type"], ["oneshot"])
        self.assertEqual(service["NoNewPrivileges"], ["yes"])
        self.assertEqual(service["ProtectSystem"], ["strict"])
        program = Path(service["ExecStart"][0])
        self.assertIn(f"readonly PROGRAM_DIR={program.parent}\n", installer)
        self.assertTrue((DEPLOY / program.name).is_file())

    def test_service_reads_token_and_state_from_expected_paths(self):
        service = read_unit("sogang-notices.service")
        state_directory = f"/var/lib/{service['StateDirectory'][0]}"
        environment = dict(
            entry.split("=", 1) for entry in service["Environment"]
        )

        self.assertEqual(
            Path(service["EnvironmentFile"][0]).parent,
            settings.WRITER_HOST_GRANT_PATH.parent,
        )
        self.assertNotIn("NOTION_TOKEN", environment)
        for name in (
            "CRAWLER_STATE_PATH",
            "CRAWLER_SNAPSHOT_PATH",
            "CRAWLER_INCIDENT_PATH",
        ):
            self.assertTrue(environment[name].startswith(f"{state_directory}/"))

    def test_new_server_settings_list_every_value_to_fill_in(self):
        installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
        template = installer.split("printf '", 1)[1].split("'", 1)[0]

        self.assertEqual(
            template.split("\\n"),
            [
                "NOTION_TOKEN=",
                "NOTION_DB_ID=",
                "NOTION_DATA_SOURCE_ID=",
                "SUCCESS_PING_URL=",
                "",
            ],
        )

    def test_service_time_limit_covers_code_update_and_sync(self):
        service = read_unit("sogang-notices.service")
        environment = dict(
            entry.split("=", 1) for entry in service["Environment"]
        )
        runner = (DEPLOY / "run.sh").read_text(encoding="utf-8")
        update_limit = int(runner.split("timeout ", 1)[1].split()[0])

        self.assertGreater(
            int(service["TimeoutStartSec"][0]),
            int(environment["INTERNAL_DEADLINE_SECONDS"]) + update_limit,
        )

    def test_installer_allows_writes_only_on_this_host(self):
        installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
        grant = settings.WRITER_HOST_GRANT_PATH

        self.assertIn(f"readonly CONFIG_DIR={grant.parent}\n", installer)
        self.assertIn(
            f'install -m 644 {settings.MACHINE_ID_PATH} "${{CONFIG_DIR}}/{grant.name}"',
            installer,
        )


if __name__ == "__main__":
    unittest.main()
