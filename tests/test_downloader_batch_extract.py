"""
Regression tests for a real bug found via log review: yf.download(...,
group_by="ticker") — which _download_batch always passes — puts the
TICKER at column level 0 and the OHLCV FIELD at level 1 (e.g.
('TCS.NS', 'Close')). _extract_symbol_robust used to check `symbol`
against level 1 and call `.xs(symbol, level=1)`, which compares a
ticker like "TCS.NS" against field names ("Open"/"High"/.../"Volume")
— never a match, for any symbol, in any batch, ever. Every extraction
came back empty, and the caller (correctly, given a genuinely empty
DataFrame) treated that as "nothing new to save" — so every batch
logged saved=N with zero warnings while never writing a single row via
the batch path. Only the two benchmarks (^NSEI/^CNX500), which use a
separate single-ticker yf.Ticker().history() path, were ever actually
refreshed. See downloader.py's _extract_symbol_robust docstring.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import pandas as pd
import pytest

import downloader


def _make_groupby_ticker_response(tickers, n=5, start="2026-01-01"):
    """Shaped exactly like yf.download(tickers, group_by='ticker')
    returns for a multi-symbol request: MultiIndex columns with the
    TICKER at level 0 and the FIELD at level 1."""
    dates = pd.bdate_range(start, periods=n)
    fields = ["Open", "High", "Low", "Close", "Volume"]
    cols = pd.MultiIndex.from_product([tickers, fields])
    data = {}
    for i, t in enumerate(tickers):
        base = 100.0 + i * 10
        closes = base + np.arange(n, dtype=float)
        data[(t, "Open")] = closes
        data[(t, "High")] = closes + 1
        data[(t, "Low")] = closes - 1
        data[(t, "Close")] = closes
        data[(t, "Volume")] = np.full(n, 100_000.0)
    df = pd.DataFrame(data, index=dates)
    df.columns = cols
    return df


class TestExtractSymbolRobust:
    def test_extracts_correct_data_for_a_present_symbol(self):
        raw = _make_groupby_ticker_response(["TCS.NS", "INFY.NS"])
        out = downloader._extract_symbol_robust(raw, "TCS.NS", n_syms=2)
        assert out is not None
        assert not out.empty
        assert list(out.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert out["Close"].iloc[0] == pytest.approx(100.0)

    def test_returns_none_not_empty_df_for_an_absent_symbol(self):
        """The critical distinction the old code got backwards: a
        symbol genuinely missing from the response is a FAILURE (gets
        queued for retry via the single-ticker fallback), not silent
        success. Returning an empty-but-not-None DataFrame here — as
        the old buggy level=1 check did for literally every symbol —
        is exactly what let batches report saved=N while writing
        nothing, with no warning anywhere in the logs."""
        raw = _make_groupby_ticker_response(["TCS.NS", "INFY.NS"])
        out = downloader._extract_symbol_robust(raw, "RELIANCE.NS", n_syms=2)
        assert out is None

    def test_every_real_symbol_in_a_large_batch_is_found(self):
        """Direct regression for the group_by='ticker' level mismatch:
        every real symbol must be extracted, not just incidentally the
        first/only one — xs() with the wrong level can sometimes
        appear to "work" for a batch of 1 while still being wrong in
        general."""
        tickers = ["TCS.NS", "INFY.NS", "RELIANCE.NS", "HDFCBANK.NS", "SBIN.NS"]
        raw = _make_groupby_ticker_response(tickers)
        for t in tickers:
            out = downloader._extract_symbol_robust(raw, t, n_syms=len(tickers))
            assert out is not None and not out.empty, f"{t} was not extracted"


class TestDownloadBatchEndToEnd:
    """Exercises _download_batch itself (not just the extraction
    helper) so a future regression that reintroduces this class of bug
    — anywhere in the batch path, not just this one level check — gets
    caught by an actual "was a file written" assertion, not just a
    unit-level check on the extractor."""

    def test_batch_download_actually_writes_parquet_files(self, tmp_path, monkeypatch):
        """The regression this guards against: batches used to report
        saved=N for every symbol while _merge_and_save was never
        called for any of them — the Parquet cache stayed empty
        forever, silently, run after run. After the fix, a successful
        batch must leave real files on disk with the expected rows."""
        monkeypatch.setattr(downloader, "DAILY_DIR", tmp_path)
        tickers = ["AAA.NS", "BBB.NS"]
        raw = _make_groupby_ticker_response(tickers, n=10)

        with patch("downloader.yf.download", return_value=raw):
            saved, timed_out, rate_limited = downloader._download_batch(tickers)

        assert saved == 2
        assert timed_out == []
        assert rate_limited == []

        for t in tickers:
            p = downloader._parquet_path(t)
            assert p.exists(), f"{t}: no parquet file was written despite saved=2"
            df = pd.read_parquet(p)
            assert len(df) == 10

    def test_symbol_missing_from_response_is_queued_for_retry_not_silently_saved(
        self, tmp_path, monkeypatch,
    ):
        """yfinance can legitimately drop a symbol from a batch
        response (delisted/renamed/no data). That must surface as a
        retry candidate, never as a quiet 'saved' with no file on
        disk."""
        monkeypatch.setattr(downloader, "DAILY_DIR", tmp_path)
        raw = _make_groupby_ticker_response(["AAA.NS"], n=5)   # BBB.NS absent from the response

        with patch("downloader.yf.download", return_value=raw):
            saved, timed_out, rate_limited = downloader._download_batch(["AAA.NS", "BBB.NS"])

        assert saved == 1
        assert timed_out == ["BBB.NS"]
        assert downloader._parquet_path("AAA.NS").exists()
        assert not downloader._parquet_path("BBB.NS").exists()

    def test_data_completeness_summary_reflects_real_saved_files(self, tmp_path, monkeypatch):
        """End-to-end sanity check on the diagnostic that first
        surfaced this bug in the scanner's own logs: after a batch
        that genuinely saved files, the completeness summary must
        report them as present, not 'missing' with 0 average rows —
        which is what it showed for 100% of 2288 symbols on the run
        that prompted this fix, despite every batch log line claiming
        full success."""
        monkeypatch.setattr(downloader, "DAILY_DIR", tmp_path)
        tickers = ["AAA.NS", "BBB.NS", "CCC.NS"]
        raw = _make_groupby_ticker_response(tickers, n=20)

        with patch("downloader.yf.download", return_value=raw):
            downloader._download_batch(tickers)

        summary = downloader._log_data_completeness_summary(tickers)
        assert summary["missing_count"] == 0
        assert summary["avg_rows_per_symbol"] == pytest.approx(20.0)
        assert summary["newest_date"] is not None
