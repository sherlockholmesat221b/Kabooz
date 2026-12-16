# tests/test_info_helpers.py
from kabooz.cli.info import _fmt_unix_date


def test_fmt_unix_date_none_returns_empty():
    assert _fmt_unix_date(None) == ""


def test_fmt_unix_date_zero_returns_empty():
    # Zero is the "unset timestamp" sentinel; must not render 1970-01-01
    assert _fmt_unix_date(0) == ""


def test_fmt_unix_date_epoch_one():
    assert _fmt_unix_date(1) == "1970-01-01"


def test_fmt_unix_date_known_timestamp():
    # 2023-11-14 22:13:20 UTC
    assert _fmt_unix_date(1700000000) == "2023-11-14"
