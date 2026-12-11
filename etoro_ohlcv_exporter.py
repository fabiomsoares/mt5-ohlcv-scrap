#!/usr/bin/env python3
"""Download eToro candles and merge them into remote SFTP Parquet files."""

import argparse
import errno
import io
import logging
import os
import posixpath
import re
import time
import uuid
from pathlib import Path

import pandas as pd
import paramiko
import requests
from dotenv import load_dotenv

BASE_URL = "https://public-api.etoro.com/api/v1"
TIMEFRAMES = {
    "M1": "OneMinute",
    "M5": "FiveMinutes",
    "M10": "TenMinutes",
    "M15": "FifteenMinutes",
    "M30": "ThirtyMinutes",
    "H1": "OneHour",
    "H4": "FourHours",
    "D1": "OneDay",
    "W1": "OneWeek",
}
COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
LOG = logging.getLogger("etoro")


class EtoroClient:
    def __init__(self, api_key, user_key, session):
        self.api_key = api_key
        self.user_key = user_key
        self.session = session
        self.last_request = None

    def get(self, path, params=None):
        for attempt in range(5):
            if self.last_request is not None:
                delay = 2.1 - (time.monotonic() - self.last_request)
                if delay > 0:
                    time.sleep(delay)
            self.last_request = time.monotonic()
            response = self.session.get(
                BASE_URL + path,
                params=params,
                headers={
                    "x-api-key": self.api_key,
                    "x-user-key": self.user_key,
                    "x-request-id": str(uuid.uuid4()),
                    "Accept": "application/json",
                },
                timeout=30,
            )
            if response.status_code != 429 or attempt == 4:
                try:
                    response.raise_for_status()
                except requests.HTTPError as exc:
                    detail = response.text
                    if isinstance(detail, str) and detail:
                        for key in (self.api_key, self.user_key):
                            if key:
                                detail = detail.replace(key, "[REDACTED]")
                        raise requests.HTTPError(
                            f"{exc}; eToro response: {detail[:1000]}",
                            response=response,
                            request=exc.request,
                        ) from exc
                    raise
                return response.json()
            retry_after = response.headers.get("Retry-After", "")
            delay = max(float(retry_after), 2 ** attempt) if retry_after.isdigit() else 2 ** attempt
            LOG.warning("eToro rate limit reached; retrying in %s seconds", delay)
            response.close()
            time.sleep(delay)
        raise RuntimeError("eToro request retries exhausted")

    def resolve_symbols(self, symbols):
        payload = self.get("/watchlists")
        exception = payload.get("exception")
        details = []
        if isinstance(exception, dict):
            details = [str(exception[key]) for key in ("reason", "message") if exception.get(key)]
        elif exception:
            details = [str(exception)]
        detail = ": ".join(details) or "no details provided"
        for key in (self.api_key, self.user_key):
            if key:
                detail = detail.replace(key, "[REDACTED]")
        if payload.get("isSucceeded") is False:
            raise RuntimeError(f"eToro returned an unsuccessful watchlist response: {detail[:1000]}")
        if exception and (
            detail.strip().lower() != "none"
            or (isinstance(exception, dict) and exception.get("invalidItems"))
        ):
            LOG.warning("eToro reported a partial watchlist issue: %s", detail[:1000])
        if not isinstance(payload.get("watchlists"), list):
            raise ValueError("Invalid eToro watchlist response")
        found = {}
        for watchlist in payload["watchlists"]:
            for item in watchlist.get("items", []):
                market = item.get("market")
                if not isinstance(market, dict):
                    continue
                symbol = str(market.get("symbolName", "")).upper()
                instrument_id = market.get("id") or item.get("itemId")
                if symbol in symbols and instrument_id is not None:
                    instrument_id = int(instrument_id)
                    if symbol in found and found[symbol] != instrument_id:
                        raise ValueError(f"Ambiguous eToro symbol: {symbol}")
                    found[symbol] = instrument_id
        missing = sorted(set(symbols) - found.keys())
        if missing:
            truncated = any(
                isinstance(watchlist.get("totalItems"), int)
                and watchlist["totalItems"] > len(watchlist.get("items", []))
                for watchlist in payload["watchlists"]
            )
            hint = (
                "; some watchlists were truncated; move the missing symbols "
                "near the beginning of a watchlist"
                if truncated else ""
            )
            raise ValueError(
                "Symbols not found in eToro watchlists: " + ", ".join(missing) + hint
            )
        return found

    def candles(self, instrument_id, timeframe):
        payload = self.get(
            f"/market-data/instruments/{instrument_id}/history/candles/"
            f"desc/{TIMEFRAMES[timeframe]}/1000"
        )
        groups = payload.get("candles")
        if not isinstance(groups, list) or len(groups) != 1:
            raise ValueError(f"Invalid or empty candle response for instrument {instrument_id}")
        group = groups[0]
        if group.get("instrumentId", instrument_id) != instrument_id:
            raise ValueError(f"Unexpected candle instrument for {instrument_id}")
        candles = group.get("candles")
        if not isinstance(candles, list) or not candles:
            raise ValueError(f"No candles returned for instrument {instrument_id} ({timeframe})")
        frame = pd.DataFrame(candles).rename(columns={"fromDate": "timestamp"})
        frame = normalize_frame(frame)
        missing_volume = int(frame["volume"].isna().sum())
        if missing_volume:
            LOG.warning(
                "Instrument %s (%s): %s candles without volume; preserving nulls",
                instrument_id, timeframe, missing_volume,
            )
        return frame


def normalize_frame(frame):
    missing = set(COLUMNS[:-1]) - set(frame.columns)
    if missing:
        raise ValueError(f"Missing OHLCV columns: {', '.join(sorted(missing))}")
    if "volume" not in frame.columns:
        frame = frame.assign(volume=float("nan"))
    frame = frame[COLUMNS].copy()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="raise")
    for column in COLUMNS[1:]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    missing_values = frame[COLUMNS[:-1]].isna().any()
    if missing_values.any():
        raise ValueError(
            "OHLCV data contains missing values in: "
            + ", ".join(missing_values[missing_values].index)
        )
    return frame


def merge_remote(sftp, remote_path, downloaded):
    buffer = io.BytesIO()
    try:
        sftp.getfo(remote_path, buffer)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise
        existing = None
    else:
        buffer.seek(0)
        existing = normalize_frame(pd.read_parquet(buffer))
        if existing.empty:
            raise ValueError(f"Existing Parquet file is empty: {remote_path}")

    if existing is not None:
        if downloaded["timestamp"].min() > existing["timestamp"].max():
            LOG.warning(
                "%s: no overlap with existing candles; check for possible missing history",
                remote_path,
            )
        downloaded = pd.concat([existing, downloaded], ignore_index=True)
    merged = (
        downloaded.drop_duplicates(subset="timestamp", keep="last")
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    output = io.BytesIO()
    merged.to_parquet(output, index=False)
    output.seek(0)
    temporary_path = f"{remote_path}.{uuid.uuid4().hex}.tmp"
    try:
        sftp.putfo(output, temporary_path)
        sftp.posix_rename(temporary_path, remote_path)
    except (OSError, IOError):
        try:
            sftp.remove(temporary_path)
        except OSError as cleanup_error:
            if cleanup_error.errno != errno.ENOENT:
                LOG.warning("Could not remove temporary file %s: %s", temporary_path, cleanup_error)
        raise
    return len(merged)


def ensure_remote_dir(sftp, directory):
    current = "/"
    for part in directory.strip("/").split("/"):
        if not part:
            continue
        current = posixpath.join(current, part)
        try:
            sftp.stat(current)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise
            sftp.mkdir(current)


def parse_list(value):
    return [part.strip().upper() for part in value.split(",") if part.strip()]


def main(argv=None):
    load_dotenv(Path(__file__).with_name(".env"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--symbols", default=os.environ.get("ETORO_SYMBOLS", ""),
        help="comma-separated symbols in your eToro watchlists",
    )
    parser.add_argument(
        "--timeframes", default=os.environ.get("ETORO_TIMEFRAMES", "M1,M15,H1,D1"),
        help="comma-separated timeframes (default: M1,M15,H1,D1)",
    )
    args = parser.parse_args(argv)
    symbols = list(dict.fromkeys(parse_list(args.symbols)))
    timeframes = list(dict.fromkeys(parse_list(args.timeframes)))
    if not symbols or any(not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]*", s) for s in symbols):
        parser.error("provide valid comma-separated symbols with --symbols or ETORO_SYMBOLS")
    if not timeframes or any(tf not in TIMEFRAMES for tf in timeframes):
        parser.error("timeframes must be chosen from: " + ", ".join(TIMEFRAMES))

    required = [
        "ETORO_API_KEY", "ETORO_USER_KEY", "SFTP_HOST", "SFTP_USER",
        "SFTP_PASSWORD", "ETORO_SFTP_REMOTE_DIR",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        parser.error("missing environment variables: " + ", ".join(missing))
    remote_dir = os.environ["ETORO_SFTP_REMOTE_DIR"]
    if not remote_dir.startswith("/"):
        parser.error("ETORO_SFTP_REMOTE_DIR must be an absolute path")
    remote_dir = posixpath.normpath(remote_dir)
    try:
        port = int(os.environ.get("SFTP_PORT", "22"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        parser.error("SFTP_PORT must be an integer between 1 and 65535")

    with requests.Session() as session:
        client = EtoroClient(os.environ["ETORO_API_KEY"], os.environ["ETORO_USER_KEY"], session)
        instruments = client.resolve_symbols(symbols)
        with paramiko.SSHClient() as ssh:
            ssh.load_system_host_keys()
            ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
            ssh.connect(
                hostname=os.environ["SFTP_HOST"], port=port,
                username=os.environ["SFTP_USER"], password=os.environ["SFTP_PASSWORD"],
                look_for_keys=False, allow_agent=False, timeout=30,
            )
            with ssh.open_sftp() as sftp:
                ensure_remote_dir(sftp, remote_dir)
                for symbol in symbols:
                    for timeframe in timeframes:
                        frame = client.candles(instruments[symbol], timeframe)
                        remote_path = posixpath.join(remote_dir, f"{symbol}_{timeframe}.parquet")
                        count = merge_remote(sftp, remote_path, frame)
                        LOG.info("%s: saved %s candles", remote_path, count)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
