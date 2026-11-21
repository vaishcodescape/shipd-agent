import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.cleanup import ensure_clone, free_disk_warning, reclaim_disk, release_after_interrupt, release_disk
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

    def test_forced_stop_clears_everything_but_unpackaged_work(self) -> None:
        packaged = self.c
        unpackaged = Contribution(id="acme-gadgets-1", repo="acme/gadgets")
        for c, notes in ((packaged, {"solution_files": ["a.go"], "packaged": True}),
                         (unpackaged, {"solution_files": ["a.go"]})):
            for rel in ("repo/src/a.go", "gate-runs/base.xml", "artifacts/description.md"):
                path = c.root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x" * 100)
            (c.root / "notes.json").write_text(json.dumps(notes))
            c.save()
        scratch = Path(self.tmp.name) / "tmp"
        (scratch / "shipd-docker-abc").mkdir(parents=True)
        (scratch / "shipd-docker-abc" / "a.go").write_text("x" * 50)
        (scratch / "unrelated").mkdir()
        calls, logs = [], []
        listings = {
            "ps": "docker ps → exit 0\ncontrib-dev-acme-widgets-1-dev\ncontrib-dev-acme-widgets-1-gate-1a2b",
            "images": "docker images → exit 0\ncontrib-dev-acme-widgets-1:latest",
            "volume": "docker volume ls → exit 0\ncontrib-dev-acme-gadgets-1-target",
        }

        def docker(argv, **kw):
            calls.append(argv)
            if argv[1] in listings and argv[2] in ("-a", "--filter", "ls"):
                return 0, listings[argv[1]]
            return 0, ""

        with patch("contribute.cleanup.tempfile.gettempdir", return_value=str(scratch)):
            release_after_interrupt([packaged, unpackaged], run_cmd=docker, log=logs.append)

        self.assertIn(["docker", "rm", "-f", "contrib-dev-acme-widgets-1-dev",
                       "contrib-dev-acme-widgets-1-gate-1a2b"], calls)
        self.assertIn(["docker", "rmi", "-f", "contrib-dev-acme-widgets-1:latest"], calls)
        self.assertIn(["docker", "volume", "rm", "-f", "contrib-dev-acme-gadgets-1-target"], calls)
        self.assertIn(["docker", "builder", "prune", "-f"], calls)
        self.assertEqual(sorted(p.name for p in packaged.root.iterdir()), ["artifacts", "notes.json", "state.json"])
        # The unpackaged solution lives only in the clone.
        self.assertTrue((unpackaged.root / "repo" / "src" / "a.go").is_file())
        self.assertFalse((unpackaged.root / "gate-runs").exists())
        self.assertEqual(sorted(p.name for p in scratch.iterdir()), ["unrelated"])
        self.assertIn("2 container(s), 1 image(s), 1 volume(s)", logs[0])
        self.assertIn("acme-gadgets-1", logs[1])

    def test_reclaim_frees_only_finished_work(self) -> None:
        done = Contribution(id="acme-done-1", repo="acme/done", stage="submitted")
        live = Contribution(id="acme-live-1", repo="acme/live", stage="building")
        for c in (done, live):
            (c.root / "repo").mkdir(parents=True)
            c.save()
        calls = []
        reclaim_disk([done, live], finished={"submitted"}, run_cmd=lambda argv, **kw: calls.append(argv) or (0, ""),
                     log=lambda m: None)
        self.assertFalse((done.root / "repo").exists())
        self.assertTrue((live.root / "repo").exists())
        self.assertIn(["docker", "builder", "prune", "-f"], calls)
        self.assertNotIn(["docker", "rmi", "-f", image_tag(live)], calls)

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


    def upstream(self) -> Path:
        upstream = Path(self.tmp.name) / "upstream"
        upstream.mkdir()
        git(upstream, "init", "-q")
        git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        (upstream / "a.txt").write_text("base\n")
        git(upstream, "add", ".")
        git(upstream, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.c.base_commit = git(upstream, "rev-parse", "HEAD")
        return upstream

    def test_a_failed_fetch_leaves_no_half_clone_behind(self) -> None:
        upstream = self.upstream()
        with self.assertRaises(subprocess.CalledProcessError):
            ensure_clone(self.c, url="file:///nonexistent", log=lambda m: None)
        self.assertFalse(self.c.repo_dir.exists())
        ensure_clone(self.c, url=f"file://{upstream}", log=lambda m: None)
        self.assertEqual(git(self.c.repo_dir, "rev-parse", "HEAD"), self.c.base_commit)

    def test_a_clone_with_no_commit_is_fetched_again(self) -> None:
        # What an interrupted fetch left before this was checked: .git, no HEAD.
        upstream = self.upstream()
        self.c.repo_dir.mkdir(parents=True)
        git(self.c.repo_dir, "init", "-q")
        ensure_clone(self.c, url=f"file://{upstream}", log=lambda m: None)
        self.assertEqual((self.c.repo_dir / "a.txt").read_text(), "base\n")

    def test_git_commands_have_a_time_limit(self) -> None:
        self.c.base_commit = "abc"
        seen = []

        def run(argv, **kwargs):
            seen.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch("contribute.cleanup.subprocess.run", side_effect=run):
            ensure_clone(self.c, url="file:///x", log=lambda m: None)
        self.assertTrue(seen and all(seen))


if __name__ == "__main__":
    unittest.main()
