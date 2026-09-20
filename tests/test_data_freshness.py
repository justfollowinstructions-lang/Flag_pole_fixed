"""
Tests for main_flag_pole._check_data_freshness() — added alongside the
downloader.py group_by/xs fix (see tests/test_downloader_batch_extract.py)
so a silently-stalled download pipeline gets flagged loudly the same
day, instead of running unnoticed for weeks the way it did before.
"""

from __future__ import annotations

import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config as cfg
import main_flag_pole as mfp


def test_no_alert_when_data_is_fresh(caplog):
    completeness = {
        "newest_date": date.today(), "missing_count": 0, "total_symbols": 2288,
    }
    with patch("main_flag_pole._try_staleness_alert") as mock_alert, \
         caplog.at_level(logging.ERROR):
        mfp._check_data_freshness(completeness)

    mock_alert.assert_not_called()
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_no_alert_within_the_configured_tolerance(caplog):
    """A Friday->Monday weekend gap is normal — must not false-alarm."""
    completeness = {
        "newest_date": date.today() - timedelta(days=cfg.DATA_STALENESS_ALERT_DAYS),
        "missing_count": 0, "total_symbols": 2288,
    }
    with patch("main_flag_pole._try_staleness_alert") as mock_alert:
        mfp._check_data_freshness(completeness)

    mock_alert.assert_not_called()


def test_alerts_and_logs_error_when_gap_exceeds_tolerance(caplog):
    stale_date = date.today() - timedelta(days=cfg.DATA_STALENESS_ALERT_DAYS + 5)
    completeness = {"newest_date": stale_date, "missing_count": 0, "total_symbols": 2288}

    with patch("main_flag_pole._try_staleness_alert") as mock_alert, \
         caplog.at_level(logging.ERROR):
        mfp._check_data_freshness(completeness)

    mock_alert.assert_called_once_with(stale_date, 0, 2288)
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_alerts_when_no_data_found_at_all(caplog):
    """The exact scenario from the Aug 27 full-refresh run: newest_date
    is None because not a single symbol has any data."""
    completeness = {"newest_date": None, "missing_count": 2288, "total_symbols": 2288}

    with patch("main_flag_pole._try_staleness_alert") as mock_alert, \
         caplog.at_level(logging.ERROR):
        mfp._check_data_freshness(completeness)

    mock_alert.assert_called_once_with(None, 2288, 2288)
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_handles_missing_completeness_dict_gracefully():
    """run_download() always returns a dict now, but this guard
    shouldn't crash the whole run even if a future refactor slips and
    it comes back None/empty."""
    with patch("main_flag_pole._try_staleness_alert") as mock_alert:
        mfp._check_data_freshness(None)
        mfp._check_data_freshness({})

    mock_alert.assert_not_called()


def test_alert_failure_is_swallowed_not_propagated(caplog):
    """A broken Telegram alert must never fail the scan it's trying to
    warn about."""
    completeness = {"newest_date": None, "missing_count": 2288, "total_symbols": 2288}
    with patch("main_flag_pole.notify_data_staleness", side_effect=RuntimeError("boom")), \
         caplog.at_level(logging.ERROR):
        mfp._check_data_freshness(completeness)   # should not raise
