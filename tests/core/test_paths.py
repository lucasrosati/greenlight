"""Checkout path authorization (AC5): realpath inside an authorized root, top level, main worktree."""
import os
import pathlib
import unittest

from greenlight_core import paths
from support import World


class Roots(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def test_root_must_be_absolute_existing_and_not_filesystem_root_or_home(self):
        for bad in ["/", "relative/dir", str(self.w.tmp / "missing"), str(self.w.home)]:
            with self.subTest(bad):
                with self.assertRaises(paths.PathError):
                    paths.authorized_roots([bad], home=self.w.home, greenlight_home=self.w.ghome)

    def test_greenlight_home_inside_a_root_is_refused(self):
        with self.assertRaises(paths.PathError):
            paths.authorized_roots([str(self.w.tmp)], home=self.w.home, greenlight_home=self.w.ghome)


class Checkout(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.roots = paths.authorized_roots([str(self.w.root)], home=self.w.home, greenlight_home=self.w.ghome)

    def resolve(self, p):
        return paths.resolve_checkout(str(p), self.roots, greenlight_home=self.w.ghome, env=self.w.env())

    def test_top_level_repository_inside_root(self):
        repo = self.w.repo("a")
        self.assertEqual(self.resolve(repo), repo.resolve())

    def test_relative_path_refused(self):
        self.w.repo("a")
        with self.assertRaises(paths.PathError):
            paths.resolve_checkout("a", self.roots, greenlight_home=self.w.ghome, env=self.w.env())

    def test_dotdot_traversal_out_of_root_refused(self):
        outside = self.w.tmp / "outside"
        outside.mkdir()
        self.w.git("init", "-q", str(outside))
        with self.assertRaises(paths.PathError):
            self.resolve(self.w.root / ".." / "outside")

    def test_symlink_inside_root_to_outside_refused(self):
        outside = self.w.tmp / "outside"
        outside.mkdir()
        self.w.git("init", "-q", str(outside))
        link = self.w.root / "link"
        os.symlink(outside, link)
        with self.assertRaises(paths.PathError):
            self.resolve(link)

    def test_symlink_inside_root_to_inside_resolves_to_realpath(self):
        repo = self.w.repo("a")
        link = self.w.root / "alias-link"
        os.symlink(repo, link)
        self.assertEqual(self.resolve(link), repo.resolve())

    def test_subdirectory_of_a_repository_refused(self):
        repo = self.w.repo("a")
        (repo / "sub").mkdir()
        with self.assertRaises(paths.PathError):
            self.resolve(repo / "sub")

    def test_not_a_repository_refused(self):
        d = self.w.root / "plain"
        d.mkdir()
        with self.assertRaises(paths.PathError):
            self.resolve(d)

    def test_linked_worktree_refused(self):
        repo = self.w.repo("a")
        wt = self.w.root / "a-wt"
        self.w.git("worktree", "add", "-q", str(wt), cwd=repo)
        with self.assertRaises(paths.PathError) as ctx:
            self.resolve(wt)
        self.assertIn("worktree", str(ctx.exception))

    def test_bare_repository_refused(self):
        bare = self.w.root / "b.git"
        self.w.git("init", "-q", "--bare", str(bare))
        with self.assertRaises(paths.PathError):
            self.resolve(bare)

    def test_path_under_greenlight_home_refused(self):
        roots = paths.authorized_roots([str(self.w.root)], home=self.w.home, greenlight_home=self.w.tmp / "gh-home")
        inner = self.w.tmp / "gh-home" / "worktrees" / "x"
        inner.mkdir(parents=True)
        self.w.git("init", "-q", str(inner))
        with self.assertRaises(paths.PathError) as ctx:
            paths.resolve_checkout(str(inner), roots, greenlight_home=self.w.tmp / "gh-home", env=self.w.env())
        self.assertIn("GREENLIGHT_HOME", str(ctx.exception))

    def test_missing_path_refused(self):
        with self.assertRaises(paths.PathError):
            self.resolve(self.w.root / "nope")


if __name__ == "__main__":
    unittest.main()
