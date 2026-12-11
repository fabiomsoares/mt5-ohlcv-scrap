import errno
import io
from unittest import mock

import pandas as pd
import pyarrow
import pytest
import requests

import etoro_ohlcv_exporter as exporter


def candles(*rows):
    return exporter.normalize_frame(pd.DataFrame([
        {
            "timestamp": timestamp, "open": close, "high": close,
            "low": close, "close": close, "volume": 10,
        }
        for timestamp, close in rows
    ]))


class FakeSFTP:
    def __init__(self):
        self.files = {}

    def getfo(self, path, buffer):
        if path not in self.files:
            raise FileNotFoundError(errno.ENOENT, "not found", path)
        buffer.write(self.files[path])

    def putfo(self, buffer, path):
        self.files[path] = buffer.read()

    def posix_rename(self, source, target):
        self.files[target] = self.files.pop(source)

    def remove(self, path):
        del self.files[path]


def test_remote_parquet_create_and_merge_refreshes_overlap():
    sftp = FakeSFTP()
    path = "/data/BTC_M1.parquet"
    first = candles(("2026-01-01T00:00:00Z", 1), ("2026-01-01T00:01:00Z", 2))
    second = candles(("2026-01-01T00:01:00Z", 3), ("2026-01-01T00:02:00Z", 4))

    assert exporter.merge_remote(sftp, path, first) == 2
    assert exporter.merge_remote(sftp, path, second) == 3
    result = pd.read_parquet(io.BytesIO(sftp.files[path]))
    assert result["close"].tolist() == [1, 3, 4]
    assert result["timestamp"].astype(str).tolist() == [
        "2026-01-01 00:00:00+00:00",
        "2026-01-01 00:01:00+00:00",
        "2026-01-01 00:02:00+00:00",
    ]
    assert list(sftp.files) == [path]


def test_remote_read_failure_does_not_replace_existing_file():
    sftp = FakeSFTP()
    sftp.getfo = mock.Mock(side_effect=PermissionError(errno.EACCES, "denied"))
    sftp.putfo = mock.Mock()
    with pytest.raises(PermissionError):
        exporter.merge_remote(sftp, "/data/BTC_M1.parquet", candles(("2026-01-01T00:00:00Z", 1)))
    sftp.putfo.assert_not_called()


def test_corrupt_remote_file_is_not_overwritten():
    sftp = FakeSFTP()
    path = "/data/BTC_M1.parquet"
    sftp.files[path] = b"not parquet"
    with pytest.raises(pyarrow.ArrowInvalid):
        exporter.merge_remote(sftp, path, candles(("2026-01-01T00:00:00Z", 1)))
    assert sftp.files == {path: b"not parquet"}


def test_failed_atomic_replace_preserves_remote_and_cleans_temporary():
    sftp = FakeSFTP()
    path = "/data/BTC_M1.parquet"
    exporter.merge_remote(sftp, path, candles(("2026-01-01T00:00:00Z", 1)))
    original = sftp.files[path]
    sftp.posix_rename = mock.Mock(side_effect=OSError("unsupported"))
    with pytest.raises(OSError, match="unsupported"):
        exporter.merge_remote(sftp, path, candles(("2026-01-01T00:01:00Z", 2)))
    assert sftp.files == {path: original}


def test_missing_overlap_logs_possible_gap(caplog):
    sftp = FakeSFTP()
    path = "/data/BTC_M1.parquet"
    exporter.merge_remote(sftp, path, candles(("2026-01-01T00:00:00Z", 1)))
    exporter.merge_remote(sftp, path, candles(("2026-01-02T00:00:00Z", 2)))
    assert "possible missing history" in caplog.text


def test_candles_use_latest_1000_and_require_valid_response():
    session = mock.Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {
        "candles": [{
            "instrumentId": 123,
            "candles": [{
                "fromDate": "2026-01-01T00:00:00Z", "open": 1, "high": 2,
                "low": 1, "close": 2, "volume": 0,
            }],
        }]
    }
    client = exporter.EtoroClient("api", "user", session)
    frame = client.candles(123, "M15")
    assert session.get.call_args.args[0].endswith("/123/history/candles/desc/FifteenMinutes/1000")
    assert list(frame.columns) == exporter.COLUMNS
    assert frame["volume"].tolist() == [0]
    session.get.return_value.json.return_value = {"candles": []}
    client.last_request = None
    with pytest.raises(ValueError, match="empty candle response"):
        client.candles(123, "M15")


@pytest.mark.parametrize("volume", [None, "absent"])
def test_missing_volume_is_preserved_in_remote_parquet(volume, caplog):
    session = mock.Mock()
    session.get.return_value.status_code = 200
    candle = {
        "fromDate": "2026-01-01T00:00:00Z", "open": 1, "high": 2,
        "low": 1, "close": 2,
    }
    if volume != "absent":
        candle["volume"] = volume
    session.get.return_value.json.return_value = {
        "candles": [{"instrumentId": 123, "candles": [candle]}],
    }
    frame = exporter.EtoroClient("api", "user", session).candles(123, "M1")
    assert pd.isna(frame.loc[0, "volume"])
    assert "without volume" in caplog.text
    sftp = FakeSFTP()
    path = "/data/USDJPY_M1.parquet"
    exporter.merge_remote(sftp, path, frame)
    exporter.merge_remote(sftp, path, frame)
    result = pd.read_parquet(io.BytesIO(sftp.files[path]))
    assert pd.isna(result.loc[0, "volume"])


def test_invalid_candle_data_is_rejected():
    with pytest.raises(ValueError, match="Missing OHLCV columns"):
        exporter.normalize_frame(pd.DataFrame([{"timestamp": "2026-01-01T00:00:00Z"}]))
    with pytest.raises(ValueError, match="missing values"):
        frame = candles(("2026-01-01T00:00:00Z", 1))
        frame.loc[0, "close"] = None
        exporter.normalize_frame(frame)


def test_watchlist_symbol_resolution_and_missing_symbols():
    client = exporter.EtoroClient("api", "user", mock.Mock())
    client.get = mock.Mock(return_value={"watchlists": [
        {"items": [{"itemId": 123, "market": {"symbolName": "BTC"}}]},
        {"items": [{"market": {"id": 321, "symbolName": "EURUSD"}}]},
    ]})
    assert client.resolve_symbols(["BTC", "EURUSD"]) == {"BTC": 123, "EURUSD": 321}
    with pytest.raises(ValueError, match="AAPL"):
        client.resolve_symbols(["AAPL"])


def test_watchlist_success_with_partial_exception_resolves_symbols(caplog):
    client = exporter.EtoroClient("api", "user", mock.Mock())
    client.get = mock.Mock(return_value={
        "isSucceeded": True,
        "exception": {"reason": "PartialFailure", "message": "Some items unavailable"},
        "watchlists": [
            {"items": [{"itemId": 123, "market": {"symbolName": "BTC"}}]},
        ],
    })
    assert client.resolve_symbols(["BTC"]) == {"BTC": 123}
    assert "PartialFailure" in caplog.text


@pytest.mark.parametrize("exception", ["None", {"reason": "None"}])
def test_watchlist_no_exception_sentinel_does_not_warn(exception, caplog):
    client = exporter.EtoroClient("api", "user", mock.Mock())
    client.get = mock.Mock(return_value={
        "isSucceeded": True, "exception": exception,
        "watchlists": [{"items": [{"itemId": 123, "market": {"symbolName": "BTC"}}]}],
    })
    assert client.resolve_symbols(["BTC"]) == {"BTC": 123}
    assert "partial watchlist issue" not in caplog.text


def test_watchlist_unsuccessful_response_reports_reason():
    client = exporter.EtoroClient("api-secret", "user-secret", mock.Mock())
    client.get = mock.Mock(return_value={
        "isSucceeded": False,
        "exception": {"reason": "RequestFailed", "message": "api-secret"},
        "watchlists": [],
    })
    with pytest.raises(RuntimeError, match=r"RequestFailed.*\[REDACTED\]"):
        client.resolve_symbols(["BTC"])


def test_watchlist_request_matches_reference_without_page_size():
    session = mock.Mock()
    response = session.get.return_value
    response.status_code = 200
    response.json.return_value = {"watchlists": [
        {"items": [{"itemId": 123, "market": {"symbolName": "BTC"}}]},
    ]}
    client = exporter.EtoroClient("api", "user", session)
    assert client.resolve_symbols(["BTC"]) == {"BTC": 123}
    assert session.get.call_args.kwargs["params"] is None


def test_missing_symbol_reports_truncated_watchlist():
    client = exporter.EtoroClient("api", "user", mock.Mock())
    client.get = mock.Mock(return_value={"watchlists": [
        {"totalItems": 2, "items": [{"itemId": 123, "market": {"symbolName": "BTC"}}]},
    ]})
    with pytest.raises(ValueError, match="watchlists were truncated"):
        client.resolve_symbols(["EURUSD"])


def test_http_error_includes_redacted_api_error():
    response = mock.Mock(status_code=422, text='{"errorMessage":"invalid api-secret"}')
    response.raise_for_status.side_effect = requests.HTTPError(
        "422 Client Error", response=response
    )
    session = mock.Mock()
    session.get.return_value = response
    with pytest.raises(requests.HTTPError) as error:
        exporter.EtoroClient("api-secret", "user-secret", session).get("/watchlists")
    assert "invalid [REDACTED]" in str(error.value)
    assert "api-secret" not in str(error.value)


def test_rate_limit_retry_honors_retry_after(monkeypatch):
    session = mock.Mock()
    rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "7"})
    ok = mock.Mock(status_code=200)
    ok.json.return_value = {"ok": True}
    session.get.side_effect = [rate_limited, ok]
    sleep = mock.Mock()
    monkeypatch.setattr(exporter.time, "sleep", sleep)
    monkeypatch.setattr(exporter.time, "monotonic", lambda: 10)
    client = exporter.EtoroClient("api", "user", session)
    assert client.get("/test") == {"ok": True}
    assert mock.call(7.0) in sleep.call_args_list
    assert session.get.call_count == 2
    rate_limited.close.assert_called_once()


def test_http_error_is_not_silenced():
    session = mock.Mock()
    session.get.return_value.status_code = 403
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("forbidden")
    with pytest.raises(requests.HTTPError):
        exporter.EtoroClient("api", "user", session).get("/test")


def test_main_runs_each_symbol_and_timeframe(monkeypatch):
    for key, value in {
        "ETORO_API_KEY": "api", "ETORO_USER_KEY": "user",
        "SFTP_HOST": "host", "SFTP_USER": "login", "SFTP_PASSWORD": "password",
        "ETORO_SFTP_REMOTE_DIR": "/etoro",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(exporter, "load_dotenv", lambda *_: None)
    client = mock.Mock()
    client.resolve_symbols.return_value = {"BTC": 123, "EURUSD": 321}
    monkeypatch.setattr(exporter, "EtoroClient", mock.Mock(return_value=client))
    monkeypatch.setattr(exporter, "ensure_remote_dir", mock.Mock())
    merge = mock.Mock(return_value=1)
    monkeypatch.setattr(exporter, "merge_remote", merge)
    exporter.main(["--symbols", "btc,EURUSD", "--timeframes", "M1,H1"])
    assert client.candles.call_args_list == [
        mock.call(123, "M1"), mock.call(123, "H1"),
        mock.call(321, "M1"), mock.call(321, "H1"),
    ]
    assert [call.args[1] for call in merge.call_args_list] == [
        "/etoro/BTC_M1.parquet", "/etoro/BTC_H1.parquet",
        "/etoro/EURUSD_M1.parquet", "/etoro/EURUSD_H1.parquet",
    ]
