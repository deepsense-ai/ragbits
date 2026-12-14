"""Exercise the piped bootstrap without installing anything on the test machine."""

import importlib.util
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "desktop_install", Path(__file__).parents[1] / "channels/rb2-desktop/src/rb2/desktop/install.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DesktopInstallerTest(unittest.TestCase):
    def test_linux_install_update_and_failed_download(self):
        self.check_install("linux", "Linux")

    def test_macos_existing_app_update(self):
        self.check_install("macos", "Darwin")

    def check_install(self, platform, system):
        with tempfile.TemporaryDirectory() as tmp:
            # Resolved, so it matches what the installed symlink resolves to: on macOS the temp dir
            # sits under /var, a symlink to /private/var.
            root = Path(tmp).resolve()
            mock = root / "mock"
            mock.mkdir()
            for name, body in {
                "uname": f"echo {system}",
                "curl": 'if [ "${FAIL_DOWNLOAD:-}" = 1 ]; then exit 22; fi\ncp "$ARCHIVE" "$4"',
            }.items():
                path = mock / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            archive = root / "client.zip"
            env = {
                **os.environ,
                "HOME": str(root),
                "XDG_DATA_HOME": str(root / "data"),
                "PATH": f"{mock}:{os.environ['PATH']}",
                "ARCHIVE": str(archive),
            }
            script = module.install_script(platform, "https://example.com/agent/api/desktop/download/linux")

            def run(**extra):
                return subprocess.run(["bash"], input=script, text=True, env={**env, **extra}, capture_output=True)

            def bundle(version):
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr("ragbits-desktop/ragbits-desktop", version)
                    z.writestr("ragbits-desktop/ragbits-desktop.toml", 'server = "initial"')

            bundle("version one")
            first = run()
            self.assertEqual(first.returncode, 0, first.stderr)
            binary = root / ".local/bin/ragbits-desktop"
            self.assertEqual(binary.read_text(), "version one")
            installed = (
                root / "data/ragbits-desktop"
                if platform == "linux"
                else root / "Applications/Ragbits Desktop.app/Contents/MacOS"
            )
            self.assertEqual(binary.resolve(), installed / "ragbits-desktop")
            if platform == "linux":
                self.assertTrue((root / "data/applications/ragbits-desktop.desktop").exists())
            else:
                self.assertTrue((installed.parent / "Info.plist").exists())
            settings = installed / "ragbits-desktop.toml"
            settings.write_text('server = "saved"')
            config = root / ".config/ragbits-desktop/config.toml"
            config.parent.mkdir(parents=True)
            config.write_text('token = "keep-me"')
            # Existing .run / application-menu installations have no bin symlink.
            binary.unlink()
            bundle("version two")
            update = run()
            self.assertEqual(update.returncode, 0, update.stderr)
            self.assertEqual(binary.read_text(), "version two")
            self.assertEqual(settings.read_text(), 'server = "saved"')
            self.assertEqual(config.read_text(), 'token = "keep-me"')
            self.assertNotEqual(run(FAIL_DOWNLOAD="1").returncode, 0)
            self.assertEqual(binary.read_text(), "version two")
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("ragbits-desktop/ragbits-desktop", "incomplete payload")
            self.assertNotEqual(run().returncode, 0)
            self.assertEqual(binary.read_text(), "version two")
            self.assertEqual(list(settings.parent.glob(".install.*")), [])


if __name__ == "__main__":
    unittest.main()
