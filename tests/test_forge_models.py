"""Tests for scripts/forge_models.py. No test reads the real ~/.codex or
~/.config/forge: every path is a fixture or a temp file."""
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import forge_models as fm  # noqa: E402

FIXTURE = str(ROOT / "tests" / "fixtures" / "codex" / "models_cache.json")
TIER_MAP = {
    "trivial": ("luna", "high"),
    "standard": ("sol", "medium"),
    "complex": ("sol", "high"),
}


def lv(*efforts):
    return [{"effort": e} for e in efforts]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.missing_override = str(self.dir / "absent.json")

    def write(self, name, obj, raw=False):
        p = self.dir / name
        p.write_text(obj if raw else json.dumps(obj))
        return str(p)

    def catalog(self, models, name="cat.json"):
        return self.write(name, {"models": models})

    def override(self, obj, raw=False):
        return self.write("models.json", obj, raw=raw)


class CatalogTests(Base):
    def test_resolves_highest_version_of_family(self):
        r = fm.resolve(TIER_MAP, FIXTURE, self.missing_override)
        self.assertEqual(r.models["standard"], ("gpt-6.2-sol", "medium"))
        self.assertEqual(r.models["complex"], ("gpt-6.2-sol", "high"))
        self.assertEqual(r.models["trivial"], ("gpt-6-luna", "high"))
        self.assertEqual(r.supported_efforts["standard"],
                         ["low", "medium", "high", "xhigh"])
        self.assertEqual(r.warnings, [])

    def test_versions_compare_as_int_tuples(self):
        cat = self.catalog([
            {"slug": "gpt-6.9-sol", "visibility": "list", "supported_reasoning_levels": lv("medium", "high")},
            {"slug": "gpt-6.10-sol", "visibility": "list", "supported_reasoning_levels": lv("medium", "high")},
            {"slug": "gpt-6-luna", "visibility": "list", "supported_reasoning_levels": lv("high")},
        ])
        r = fm.resolve(TIER_MAP, cat, self.missing_override)
        self.assertEqual(r.models["standard"][0], "gpt-6.10-sol")

    def test_ignores_hidden_and_non_family_slugs(self):
        # fixture holds a hidden gpt-6.3-sol and codex-auto-review, neither with levels
        r = fm.resolve(TIER_MAP, FIXTURE, self.missing_override)
        self.assertEqual(r.models["standard"][0], "gpt-6.2-sol")

    def test_entry_missing_slug_or_visibility(self):
        for bad in ({"visibility": "list"}, {"slug": "x"}, {"slug": 3, "visibility": "list"}):
            cat = self.catalog([
                {"slug": "gpt-6-luna", "visibility": "list", "supported_reasoning_levels": lv("high")},
                bad])
            with self.assertRaises(fm.ResolutionError) as c:
                fm.resolve(TIER_MAP, cat, self.missing_override)
            self.assertIn(cat, str(c.exception))
            self.assertIn("entry 1", str(c.exception))

    def test_candidate_bad_reasoning_levels(self):
        for bad in (None, "high", ["high"], [{"effort": 3}], [{"x": 1}]):
            entry = {"slug": "gpt-6-luna", "visibility": "list"}
            if bad is not None:
                entry["supported_reasoning_levels"] = bad
            cat = self.catalog([entry])
            with self.assertRaises(fm.ResolutionError) as c:
                fm.resolve(TIER_MAP, cat, self.missing_override)
            self.assertIn("entry 0", str(c.exception))

    def test_top_level_shape(self):
        for bad in ([], {"models": "x"}, {"nope": []}):
            p = self.write("c.json", bad)
            with self.assertRaises(fm.ResolutionError) as c:
                fm.resolve(TIER_MAP, p, self.missing_override)
            self.assertIn("top level", str(c.exception))

    def test_missing_catalog(self):
        p = str(self.dir / "nope.json")
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve(TIER_MAP, p, self.missing_override)
        self.assertIn(p, str(c.exception))
        self.assertIn("run codex once to create it", str(c.exception))

    def test_unparseable_catalog(self):
        p = self.write("c.json", "{not json", raw=True)
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve(TIER_MAP, p, self.missing_override)
        self.assertIn(p, str(c.exception))


class OverrideTests(Base):
    def test_absent_override_yields_shipped(self):
        r = fm.resolve(TIER_MAP, FIXTURE, self.missing_override)
        self.assertEqual(r.models["trivial"][0], "gpt-6-luna")

    def test_partial_override_changes_only_listed(self):
        o = self.override({"standard": "terra"})
        r = fm.resolve(TIER_MAP, FIXTURE, o)
        self.assertEqual(r.models["standard"], ("gpt-6.1-terra", "medium"))
        self.assertEqual(r.models["complex"][0], "gpt-6.2-sol")
        self.assertEqual(r.models["trivial"][0], "gpt-6-luna")

    def test_malformed_override_names_file_and_key(self):
        cases = [
            ({"bogus": "sol"}, "bogus"),
            ({"standard": 3}, "standard"),
            ({"standard": "Sol6"}, "standard"),
            ({"standard": "sol-x"}, "standard"),
        ]
        for obj, key in cases:
            o = self.override(obj)
            with self.assertRaises(fm.ResolutionError) as c:
                fm.resolve(TIER_MAP, FIXTURE, o)
            self.assertIn(o, str(c.exception))
            self.assertIn(key, str(c.exception))
        o = self.override("{oops", raw=True)
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve(TIER_MAP, FIXTURE, o)
        self.assertIn(o, str(c.exception))
        o = self.override(["standard"])
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve(TIER_MAP, FIXTURE, o)
        self.assertIn(o, str(c.exception))


class ResolveErrorTests(Base):
    def test_family_without_candidate(self):
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve({"standard": ("nova", "medium")}, FIXTURE, self.missing_override)
        m = str(c.exception)
        for s in ("standard", "nova", FIXTURE):
            self.assertIn(s, m)
        self.assertNotIn(self.missing_override, m)

    def test_family_without_candidate_from_override(self):
        o = self.override({"standard": "nova"})
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve(TIER_MAP, FIXTURE, o)
        m = str(c.exception)
        for s in ("standard", "nova", FIXTURE, o):
            self.assertIn(s, m)

    def test_unsupported_effort(self):
        with self.assertRaises(fm.ResolutionError) as c:
            fm.resolve({"standard": ("terra", "high")}, FIXTURE, self.missing_override)
        m = str(c.exception)
        for s in ("standard", "gpt-6.1-terra", "high"):
            self.assertIn(s, m)


class LagWarningTests(Base):
    def test_override_behind_newest_warns(self):
        o = self.override({"standard": "luna"})
        r = fm.resolve(TIER_MAP, FIXTURE, o)
        self.assertEqual(len(r.warnings), 1)
        w = r.warnings[0]
        for s in ("standard", "gpt-6-luna", o, "6.2"):
            self.assertIn(s, w)

    def test_shipped_family_no_warning(self):
        r = fm.resolve(TIER_MAP, FIXTURE, self.missing_override)
        self.assertEqual(r.warnings, [])

    def test_override_at_newest_no_warning(self):
        o = self.override({"standard": "sol"})
        self.assertEqual(fm.resolve(TIER_MAP, FIXTURE, o).warnings, [])


class CliTests(Base):
    def run_cli(self, tier, override):
        env = {"CODEX_HOME": str(pathlib.Path(FIXTURE).parent),
               "XDG_CONFIG_HOME": str(pathlib.Path(override).parent.parent)}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fm.main(["forge_models.py", "model", tier], tier_map=TIER_MAP)
        return types.SimpleNamespace(returncode=rc, stdout=out.getvalue(),
                                     stderr=err.getvalue())

    def xdg(self, obj):
        d = self.dir / "xdg" / "forge"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "models.json"
        p.write_text(json.dumps(obj))
        return str(p)

    def test_prints_only_slug(self):
        p = self.run_cli("standard", self.xdg({}))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "gpt-6.2-sol\n")
        self.assertEqual(p.stderr, "")

    def test_failing_tier_exits_1(self):
        p = self.run_cli("standard", self.xdg({"standard": "nova"}))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, "")
        self.assertIn("nova", p.stderr)

    def test_other_tier_error_does_not_fail(self):
        p = self.run_cli("standard", self.xdg({"trivial": "nova"}))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "gpt-6.2-sol\n")

    def test_only_named_tier_warning(self):
        p = self.run_cli("standard", self.xdg({"standard": "luna", "trivial": "luna"}))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "gpt-6-luna\n")
        self.assertIn("standard", p.stderr)
        self.assertNotIn("trivial", p.stderr)

    def test_unknown_tier(self):
        p = self.run_cli("bogus", self.xdg({}))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, "")


class PathTests(unittest.TestCase):
    def test_paths_honour_env(self):
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ["CODEX_HOME"] = "/x/codex"
        os.environ["XDG_CONFIG_HOME"] = "/x/cfg"
        self.assertEqual(fm.catalog_path(), "/x/codex/models_cache.json")
        self.assertEqual(fm.override_path(), "/x/cfg/forge/models.json")
        del os.environ["CODEX_HOME"], os.environ["XDG_CONFIG_HOME"]
        self.assertTrue(fm.catalog_path().endswith("/.codex/models_cache.json"))
        self.assertTrue(fm.override_path().endswith("/.config/forge/models.json"))


if __name__ == "__main__":
    unittest.main()
