"""Identify integration tests that need the local, non-distributed datasets."""

from pathlib import Path
import unittest


DATA = Path(__file__).resolve().parents[1] / 'data'
HAS_LEGACY_INPUTS = all((DATA / filename).is_file() for filename in (
    'fall-2026.real.json', 'fall-2026.experimental.json', 'scheduling-assumptions.json',
    'curriculum/bscs-roadmap.official-2026.json',
))
requires_legacy_inputs = unittest.skipUnless(HAS_LEGACY_INPUTS, 'Requires local Bahria regression fixtures')
