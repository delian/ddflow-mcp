"""Measure how much source there is to read, and hold it (P-change-surface.smaller-code).

`size` is the ratchet on the total bytes of the package's Python source, `clones` the
near-clone report and `unused` the unreachable-code report. All three are mechanical (no
model) and are run with `scripts/ci/code-size`.
"""
