#!/usr/bin/env python3
"""Resolve forge tiers to Codex model slugs from Codex's own model catalog.

Stdlib only. The catalog (``models_cache.json``) is read-only: forge never
writes or refreshes it. Every malformed input raises ``ResolutionError`` naming
the cause; nothing falls back to another family, model or effort.
"""
import json
import os
import re
import sys

CANDIDATE_RE = re.compile(r"^gpt-(\d+(?:\.\d+)*)-([a-z]+)$")
FAMILY_RE = re.compile(r"^[a-z]+$")
TIERS = ("trivial", "standard", "complex")


class ResolutionError(Exception):
    pass


class Resolution:
    def __init__(self):
        self.models = {}
        self.warnings = []
        self.supported_efforts = {}


def catalog_path():
    base = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    return os.path.join(base, "models_cache.json")


def override_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "forge", "models.json")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        raise ResolutionError(f"{path}: not parseable JSON ({exc})")
    except OSError as exc:
        raise ResolutionError(f"{path}: unreadable ({exc})")


def _load_catalog(path):
    if not os.path.exists(path):
        raise ResolutionError(
            f"model catalog missing at {path}: run codex once to create it")
    data = _load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ResolutionError(
            f"{path}: top level must be an object with a 'models' list")
    cands = []  # (version_tuple, version_text, family, slug, efforts)
    for i, entry in enumerate(data["models"]):
        if not isinstance(entry, dict):
            raise ResolutionError(f"{path}: entry {i} is not an object")
        slug, vis = entry.get("slug"), entry.get("visibility")
        if not isinstance(slug, str) or not isinstance(vis, str):
            raise ResolutionError(
                f"{path}: entry {i} must carry string 'slug' and string 'visibility'")
        m = CANDIDATE_RE.match(slug)
        if vis != "list" or not m:
            continue
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(levels, list) or not all(
                isinstance(x, dict) and isinstance(x.get("effort"), str)
                for x in levels):
            raise ResolutionError(
                f"{path}: entry {i} ({slug}) 'supported_reasoning_levels' must be "
                "a list of objects with string 'effort'")
        vtext = m.group(1)
        cands.append((tuple(int(p) for p in vtext.split(".")), vtext, m.group(2),
                      slug, [x["effort"] for x in levels]))
    return cands


def _load_override(path):
    if not os.path.exists(path):
        return {}
    data = _load_json(path)
    if not isinstance(data, dict):
        raise ResolutionError(f"{path}: must be a JSON object of tier -> family")
    for key, val in data.items():
        if key not in TIERS:
            raise ResolutionError(
                f"{path}: unknown key '{key}' (allowed: {', '.join(TIERS)})")
        if not isinstance(val, str) or not FAMILY_RE.match(val):
            raise ResolutionError(
                f"{path}: key '{key}' must be a string matching ^[a-z]+$")
    return data


def _resolve(tier_map, tiers, cat_path, ovr_path):
    cands = _load_catalog(cat_path)
    override = _load_override(ovr_path)
    newest = max((c[0] for c in cands), default=None)
    res = Resolution()
    for tier in tiers:
        if tier not in tier_map:
            raise ResolutionError(f"unknown tier '{tier}'")
        family, effort = tier_map[tier]
        overridden = tier in override
        if overridden:
            family = override[tier]
        pool = [c for c in cands if c[2] == family]
        if not pool:
            where = f"; family came from override {ovr_path}" if overridden else ""
            raise ResolutionError(
                f"tier {tier}: no listed candidate for family '{family}' in "
                f"catalog {cat_path}{where}")
        best = max(pool, key=lambda c: c[0])
        if effort not in best[4]:
            raise ResolutionError(
                f"tier {tier}: model {best[3]} does not support effort '{effort}' "
                f"(supported: {', '.join(best[4])})")
        res.models[tier] = (best[3], effort)
        res.supported_efforts[tier] = list(best[4])
        if overridden and best[0] < newest:
            top = max(cands, key=lambda c: c[0])
            res.warnings.append(
                f"warning: tier {tier} resolves to {best[3]} via override "
                f"{ovr_path}, behind the newest version {top[1]} ({top[3]})")
    return res


def resolve(tier_map, catalog_path, override_path):
    return _resolve(tier_map, list(tier_map), catalog_path, override_path)


def resolve_tier(tier_map, tier, catalog_path, override_path):
    return _resolve(tier_map, [tier], catalog_path, override_path)


def main(argv, tier_map=None):
    if len(argv) != 3 or argv[1] != "model":
        print("usage: forge_models.py model <tier>", file=sys.stderr)
        return 2
    if tier_map is None:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from forge_common import TIER_MAP as tier_map
    try:
        res = resolve_tier(tier_map, argv[2], catalog_path(), override_path())
    except ResolutionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for w in res.warnings:
        print(w, file=sys.stderr)
    print(res.models[argv[2]][0])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
