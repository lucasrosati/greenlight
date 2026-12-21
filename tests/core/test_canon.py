"""Remote canonicalization (AC6): one spelling per GitHub repository, credentials never kept."""
import unittest

from greenlight_core import canon

SECRET = "ghp_SYNTHETICsecret0123456789"


class Canonical(unittest.TestCase):
    def test_equivalent_forms_canonicalize_to_one_value(self):
        forms = [
            "https://github.com/Synthetic/Fixture-A.git",
            "https://github.com/synthetic/fixture-a",
            "https://github.com/synthetic/fixture-a/",
            "https://GitHub.com/synthetic/fixture-a.git",
            "https://github.com:443/synthetic/fixture-a.git",
            "git@github.com:Synthetic/fixture-a.git",
            "git@github.com:synthetic/fixture-a",
            "ssh://git@github.com/synthetic/fixture-a.git",
            "ssh://git@github.com:22/synthetic/fixture-a",
            f"https://x-access-token:{SECRET}@github.com/synthetic/fixture-a.git",
            f"https://{SECRET}@github.com/synthetic/fixture-a.git",
        ]
        for url in forms:
            with self.subTest(url=canon.redact(url)):
                r = canon.canonical_remote(url)
                self.assertEqual(r.canonical, "github.com/synthetic/fixture-a")
                self.assertEqual((r.owner, r.name), ("synthetic", "fixture-a"))

    def test_dot_github_repository(self):
        self.assertEqual(canon.canonical_remote("https://github.com/o/.github.git").canonical, "github.com/o/.github")
        for bad in ["https://github.com/o/.", "https://github.com/o/..", "https://github.com/o/.git"]:
            with self.assertRaises(canon.RemoteError):
                canon.canonical_remote(bad)

    def test_newline_never_sneaks_through(self):
        for url in ["https://github.com/o/r\n", "git@github.com:o/r\n", "https://github.com/o\n/r"]:
            with self.assertRaises(canon.RemoteError):
                canon.canonical_remote(url)

    def test_dots_and_underscores_in_names(self):
        self.assertEqual(canon.canonical_remote("git@github.com:o-1/my.repo_x.git").canonical,
                         "github.com/o-1/my.repo_x")

    def test_rejected_remotes(self):
        for url in [
            "http://github.com/o/r.git",              # not TLS
            "https://gitlab.com/o/r.git",             # other host
            "https://github.com.evil.example/o/r",    # look-alike host
            "https://evil.example/github.com/o/r",
            "git@github.com.evil.example:o/r.git",
            "file:///srv/git/r.git",
            "/srv/git/r.git",
            "../r.git",
            "https://github.com/o",                   # no repository name
            "https://github.com/o/r/extra",           # extra path segment
            "https://github.com/o/../r",              # traversal
            "https://github.com/o/r.git.git",
            "https://github.com/-o/r",                # owner cannot start with '-'
            "https://github.com/o/.git",
            "https://github.com/o/r?x=1",
            "https://github.com/o/r#frag",
            "https://github.com/o%2Fx/r",
            "ext::sh -c touch% /tmp/pwned",
            "",
        ]:
            with self.subTest(url=canon.redact(url)):
                with self.assertRaises(canon.RemoteError):
                    canon.canonical_remote(url)

    def test_errors_never_carry_credentials(self):
        for url in [
            f"https://user:{SECRET}@gitlab.com/o/r.git",
            f"https://user:{SECRET}@github.com/o",
            f"http://{SECRET}@github.com/o/r",
        ]:
            with self.subTest(url=canon.redact(url)):
                with self.assertRaises(canon.RemoteError) as ctx:
                    canon.canonical_remote(url)
                self.assertNotIn(SECRET, str(ctx.exception))

    def test_redact(self):
        self.assertEqual(canon.redact(f"https://u:{SECRET}@github.com/o/r"), "https://***@github.com/o/r")
        self.assertNotIn(SECRET, canon.redact(f"ssh://{SECRET}@github.com/o/r"))
        self.assertEqual(canon.redact("git@github.com:o/r.git"), "git@github.com:o/r.git")


if __name__ == "__main__":
    unittest.main()
