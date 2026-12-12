"""Bounded structured encoders and descriptor-safe file reads, under one import.

The facades are :mod:`ddflow.adapters.fs`'s own, so there is one signature and one
delegation; the descriptor operations live in :mod:`ddflow.adapters.fsio_beneath`.
"""

from __future__ import annotations

from .fs import (
    digest_regular_file_nofollow,
    encode_json_bounded,
    read_regular_file_nofollow,
    regular_file_token_nofollow,
)

__all__ = [
    "digest_regular_file_nofollow",
    "encode_json_bounded",
    "read_regular_file_nofollow",
    "regular_file_token_nofollow",
]
