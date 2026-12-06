"""Property-based tests (run only if `hypothesis` is installed: pip install '.[dev]')."""

import unittest

try:
    from hypothesis import given, settings
    from hypothesis import strategies as st

    HAVE = True
except ImportError:  # pragma: no cover
    HAVE = False

from actor_harness.cli_runner import first_divergent_offset
from actor_harness.models import CliInvocation


@unittest.skipUnless(HAVE, "hypothesis not installed")
class PropertyTests(unittest.TestCase):
    if HAVE:

        @settings(max_examples=100, deadline=None)
        @given(st.lists(st.binary(max_size=8).filter(lambda b: b"\x00" not in b), max_size=4), st.binary(max_size=64))
        def test_invocation_json_roundtrip(self, argv, stdin):
            inv = CliInvocation.make(argv, stdin)
            self.assertEqual(CliInvocation.from_dict(inv.to_dict()), inv)

        @settings(max_examples=100, deadline=None)
        @given(st.binary(max_size=200), st.binary(max_size=200))
        def test_first_divergent_offset_is_the_common_prefix_length(self, a, b):
            off = first_divergent_offset(a, b)
            if a == b:
                self.assertIsNone(off)
            else:
                self.assertEqual(a[:off], b[:off])
                self.assertTrue(off == min(len(a), len(b)) or a[off] != b[off])


if __name__ == "__main__":
    unittest.main()
