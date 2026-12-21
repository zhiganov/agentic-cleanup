"""Check the interpreted skill's contract and exercise its Git recipes offline."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SKILL = Path(__file__).resolve().parents[3] / "skills/agentic-cleanup"
STATUS = "status --porcelain=v1 -z --untracked-files=all --ignored=matching --ignore-submodules=none"
LIST = "worktree list --porcelain -z"


class WorktreeReview(unittest.TestCase):
    def test_contract(self):
        entry = " ".join((SKILL / "SKILL.md").read_text(encoding="utf8").split())
        workflow = (SKILL / "references/workflow.md").read_text(encoding="utf8")
        recipe = " ".join(workflow.split("### Batch Git worktree review\n", 1)[1]
                          .split("\n### ", 1)[0].split())
        self.assertIn("Batch Git worktree review", entry)
        self.assertIn("Use Git registries even if sizing stopped", entry)
        for rule in (
            LIST, STATUS, "unregistered folders", "clean merged batch",
            "merge-base --is-ancestor", "exact checkout head", "A pushed branch",
            "durable retained local branch or tag", "open handles", "incoming",
            "junction or other reparse point", "hold a linked `node_modules` directory",
            "Hold providers while borrowers exist", "outside `all`", "audit A,C",
            "Stop at the report in dry-run", "private restore list",
            "repeat all checks against the approved record", "Never force",
            'git -C "$repo" worktree remove -- "$wt"', "registration absence",
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, recipe)

    def test_disposable_checkouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="test@example.invalid")

            def git(path, *args, expected=0):
                result = subprocess.run(["git", "--no-optional-locks", "-C", path, *args],
                                        env=env, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, expected, result.stderr)
                return result.stdout

            repo = root / "primary"
            git(root, "init", "-b", "main", repo)
            (repo / ".gitignore").write_text("private/\nnode_modules\n", encoding="utf8")
            git(repo, "add", ".gitignore")
            git(repo, "commit", "-m", "base")
            clean, changed, squash, pushed, detached = [
                root / name for name in ("clean checkout", "changed", "squash", "pushed", "detached")
            ]
            for branch, path in (("merged", clean), ("changed", changed),
                                 ("squash", squash), ("pushed", pushed)):
                git(repo, "worktree", "add", "-b", branch, path)
            git(repo, "worktree", "add", "--detach", detached)
            for path in (clean, squash, pushed):
                (path / "feature").write_text(path.name, encoding="utf8")
                git(path, "add", "feature")
                git(path, "commit", "-m", path.name)
            git(repo, "merge", "--ff-only", "merged")
            git(repo, "merge-base", "--is-ancestor", "merged", "main")
            # Squash onto the common base on a separate integration branch.
            git(repo, "switch", "-c", "release", "changed")
            git(repo, "merge", "--squash", "squash")
            git(repo, "commit", "-m", "landed")
            git(repo, "merge-base", "--is-ancestor", "squash", "release", expected=1)
            git(repo, "diff", "--exit-code", "squash", "release")
            git(root, "init", "--bare", root / "remote")
            git(repo, "push", root / "remote", "pushed")
            git(repo, "merge-base", "--is-ancestor", "pushed", "main", expected=1)
            git(detached, "commit", "--allow-empty", "-m", "unreferenced")
            self.assertFalse(git(detached, "for-each-ref", "--contains=HEAD", "refs/heads", "refs/tags"))
            registry = git(repo, *LIST.split())
            self.assertIn(b"\0detached\0", registry)
            self.assertIn(b"clean checkout\0", registry)

            # A clean borrower can depend on an ignored directory in another checkout.
            (squash / "node_modules").mkdir()
            if os.name != "nt":
                link = pushed / "node_modules"
                link.symlink_to(squash / "node_modules", target_is_directory=True)
                self.assertTrue(link.resolve().is_relative_to(squash))
                self.assertIn(b"!! node_modules", git(pushed, *STATUS.split()))

            selected = (changed, clean)
            self.assertTrue(all(not git(p, *STATUS.split()) for p in selected))
            (changed / "private").mkdir()
            (changed / "private/plan").write_text("keep", encoding="utf8")
            self.assertFalse(git(changed, "status", "--porcelain"))
            self.assertIn(b"!! private/", git(changed, *STATUS.split()))
            (changed / "draft").touch()
            self.assertIn(b"?? draft", git(changed, *STATUS.split()))
            head = git(clean, "rev-parse", "HEAD")
            # Only the fixture's approved, still-clean path gets removed.
            self.assertEqual([p for p in selected if not git(p, *STATUS.split())], [clean])
            git(repo, "worktree", "remove", "--", clean)
            self.assertFalse(clean.exists())
            self.assertNotIn(b"clean checkout\0", git(repo, *LIST.split()))
            self.assertEqual(git(repo, "rev-parse", "refs/heads/merged"), head)
            self.assertTrue(all(p.exists() for p in (changed, squash, pushed, detached)))


if __name__ == "__main__":
    unittest.main()
