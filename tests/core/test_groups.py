"""CI runs this suite on macOS in groups (`core-macos` in ci.yml): together they are the whole suite, each test once."""
import re
import unittest

from support import ROOT

CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


class Groups(unittest.TestCase):
    maxDiff = None  # name every test that is left out

    def test_every_test_is_in_exactly_one_group(self):
        groups = re.findall(r"^ +modules: (\S.*)$", CI, re.M)
        self.assertEqual(len(groups), CI.count("- group: "))  # with no names, unittest can pass without a test
        named = " ".join(groups).split()
        here = str(ROOT / "tests/core")
        whole = unittest.TestLoader().discover(here, top_level_dir=here)
        self.assertCountEqual(ids(unittest.TestLoader().loadTestsFromNames(named)), ids(whole))
        self.assertIn('-m unittest -v ${{ matrix.modules }}\n', CI)
