import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.cleanup import ensure_clone, free_disk_warning, release_disk
from contribute.gates import image_tag
from contribute.state import Contribution


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class CleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()
        self.c = Contribution(id="acme-widgets-1", repo="acme/widgets")

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_release_disk_keeps_only_what_a_revision_needs(self) -> None:
        for rel in ("repo/src/a.go", "gate-runs/base.xml", "runs/r1.json",
                    "artifacts/test.patch", "artifacts/solution.patch"):
            path = self.c.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x" * 100)
        self.c.save()
        calls, logs = [], []
        tag = image_tag(self.c)

        def docker(argv, **kw):
            calls.append(argv)
            if argv[:3] == ["docker", "volume", "ls"]:
                return 0, f"docker volume ls → exit 0\n{tag}-target\n{tag}-gate-1-abc"
            return 0, ""

        release_disk(self.c, run_cmd=docker, log=logs.append)

        self.assertEqual(sorted(p.name for p in self.c.root.iterdir()), ["artifacts", "state.json"])
        self.assertTrue(self.c.artifact("solution.patch").is_file())
        self.assertIn(["docker", "rmi", "-f", tag], calls)
        self.assertIn(["docker", "volume", "rm", "-f", f"{tag}-target", f"{tag}-gate-1-abc"], calls)
        self.assertIn("300 B", logs[0])
        self.assertIn(["docker", "builder", "prune", "-f"], calls)

    def test_low_disk_is_reported(self) -> None:
        Usage = type("Usage", (), {})
        low, plenty = Usage(), Usage()
        low.free, plenty.free = 6 * 1024**3, 80 * 1024**3
        missing = Path(self.tmp.name) / "not" / "made" / "yet"
        with patch("contribute.cleanup.shutil.disk_usage", return_value=low):
            self.assertIn("6.0 GB free", free_disk_warning(missing))
        with patch("contribute.cleanup.shutil.disk_usage", return_value=plenty):
            self.assertIsNone(free_disk_warning(missing))

    def test_ensure_clone_fetches_only_the_base_commit(self) -> None:
        upstream = Path(self.tmp.name) / "upstream"
        upstream.mkdir()
        git(upstream, "init", "-q")
        git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        (upstream / "a.txt").write_text("base\n")
        git(upstream, "add", ".")
        git(upstream, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.c.base_commit = git(upstream, "rev-parse", "HEAD")
        (upstream / "a.txt").write_text("the upstream solution\n")
        git(upstream, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "later")

        ensure_clone(self.c, url=f"file://{upstream}", log=lambda m: None)
        self.assertEqual(git(self.c.repo_dir, "rev-parse", "HEAD"), self.c.base_commit)
        self.assertEqual((self.c.repo_dir / "a.txt").read_text(), "base\n")
        self.assertEqual(git(self.c.repo_dir, "rev-list", "--all", "--count"), "1")

        # Already there: nothing fetched (an unreachable url would fail).
        ensure_clone(self.c, url="file:///nonexistent", log=lambda m: None)


if __name__ == "__main__":
    unittest.main()
