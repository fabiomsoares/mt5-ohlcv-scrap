# OHLCV exporters

This repository collects OHLCV data from MetaTrader 5 and eToro and uploads it
over SFTP:

- **eToro:** downloads candles from the read-only public API and merges them
  into one Parquet file per symbol and timeframe on the SFTP server.
- **MT5:** scrapes bars from a running terminal, saves headerless UTF-16 CSV
  files (MT5 export format), and uploads them over SFTP.

## Files
- `mt5_ohlcv_exporter.py` – the script
- `etoro_ohlcv_exporter.py` – eToro Parquet exporter
- `requirements-etoro.txt` – eToro dependencies (native Python)
- `requirements.txt` – runtime dependencies (Wine/Windows Python)
- `requirements-dev.txt` – test dependencies (native `python3`)
- `run.sh.example` – Linux launcher template
- `scripts/setup_wine_python.sh` – one-time Wine Python setup
- `tests/` – mocked tests
- `.env.example` – list of supported environment variables

## eToro exporter

Use Python 3.10 or later on Linux, without Wine or MetaTrader 5:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-etoro.txt
cp .env.example .env  # only if you do not already have an .env
```

In `.env`, set `ETORO_API_KEY` and `ETORO_USER_KEY` to your eToro API and
user keys, and set `SFTP_HOST`, `SFTP_PORT`, `SFTP_USER`, `SFTP_PASSWORD`, and
`ETORO_SFTP_REMOTE_DIR`. The last variable is separate from the MT5
`SFTP_REMOTE_DIR`; for example, use `/home/fabiosoares/fabiosoares.com/etoro`.
The exporter loads the repository's `.env`; already-exported environment
variables take precedence. Keep credentials private and do not commit `.env`.

The SFTP server's host key must already be trusted in your user's SSH
`known_hosts` file. Verify its fingerprint with the server administrator before
adding it. The server must support the SFTP `posix-rename@openssh.com`
extension: the exporter uploads a temporary file and atomically replaces the
destination. If the extension is unavailable, the export fails rather than
deleting the existing file.

Add your requested symbols to an eToro watchlist, then supply a comma-separated
list on the command line or in `ETORO_SYMBOLS`:

```bash
python etoro_ohlcv_exporter.py --symbols EURUSD,BTC
# Override the default timeframes if needed:
python etoro_ohlcv_exporter.py --symbols EURUSD,BTC --timeframes M1,H1
```

The watchlist request uses eToro's default page size. If a large watchlist is
truncated and a requested symbol is not found, move it near the beginning of a
watchlist.

The default timeframes are `M1,M15,H1,D1`; set `ETORO_TIMEFRAMES` or pass
`--timeframes` to change them. Available timeframes are `M1`, `M5`, `M10`,
`M15`, `M30`, `H1`, `H4`, `D1`, and `W1`. Each run requests up to 1,000
candles per symbol/timeframe, the documented maximum for one request. The API
does not document a date cursor for older candles, so this is not guaranteed
to backfill all historical data. Run often enough to overlap the previous
download, especially for M1; a lack of overlap is logged as a possible gap.

Files are named `SYMBOL_TIMEFRAME.parquet`, for example `EURUSD_M1.parquet`.
They contain UTC `timestamp`, `open`, `high`, `low`, `close`, and `volume`
columns. Volume may be null when eToro does not provide it; missing timestamps
or prices are rejected. Existing data is downloaded and merged by timestamp; newly downloaded
candles replace overlapping rows, including a still-forming candle. Missing or
invalid API data and unreadable remote files cause an error rather than
overwriting existing data. The exporter spaces API requests by at least 2.1
seconds and retries HTTP 429 responses using `Retry-After` when provided.
Other applications using the same API key share its quota. Run only one
exporter at a time for a given remote file to avoid lost updates.

## MT5 requirements
`MetaTrader5` is a **Windows-only** package. There are two separate Python setups:

| Purpose | Python | Where |
|---|---|---|
| Mocked tests | native Ubuntu `python3` / `pip3` | Linux |
| Real scraper | Windows Python installed inside Wine | Wine |

Ubuntu has `python3` / `pip3`, not `python` / `pip`.

### 1. Run the mocked tests (native Ubuntu, no MT5/Wine/SFTP needed)
```bash
sudo apt install python3 python3-pip
python3 -m pip install -r requirements-dev.txt
python3 -m pytest
```
(On newer Ubuntu use a venv: `python3 -m venv .venv && . .venv/bin/activate` first.)

### 2. Install Windows Python inside Wine (one time)
```bash
sudo apt install wine curl
./scripts/setup_wine_python.sh
```
This downloads Windows Python (default 3.11.9, override with `PYTHON_VERSION`)
into `C:\Python311` and installs `requirements.txt` with it
(override the path with `WINE_PYTHON_EXE`). Also install and start the MT5
terminal in Wine.

### 3. Run the scraper
```bash
cp run.sh.example run.sh && chmod +x run.sh   # edit the values
./run.sh
# or directly:
wine 'C:\Python311\python.exe' mt5_ohlcv_exporter.py
```
On Windows: `pip install -r requirements.txt` and `python mt5_ohlcv_exporter.py`.

### Troubleshooting
- `python: command not found` / `pip: command not found` on Ubuntu: use `python3` / `pip3`.
- `wine python` fails with "no application associated with the specified file":
  Wine has no `python` on its PATH. Install Windows Python with
  `scripts/setup_wine_python.sh` and call the full path
  (`wine 'C:\Python311\python.exe' ...`).
- `MetaTrader5 package is not available`: you ran the script with Ubuntu's
  `python3`; run it with the Wine Python instead.

## Configuration (environment variables)
Credentials are never stored in the code.

| Variable | Required | Default |
|---|---|---|
| `SFTP_PASSWORD` | yes | – |
| `SFTP_HOST` | no | `ftp.server.com` |
| `SFTP_USER` | no | `user` |
| `SFTP_PORT` | no | `22` |
| `SFTP_REMOTE_DIR` | no | `/home/user/server.com/path` |
| `LOCAL_MT5_DIR` | no | `/home/ubuntu/.wine/drive_c/users/ubuntu/Documents` (Linux) / `C:\users\ubuntu\Documents` (Windows/Wine) |

```bash
export SFTP_PASSWORD="sftp_password"
export SFTP_HOST="ftp.server.com"
export SFTP_USER="user"
export SFTP_PORT=22
export SFTP_REMOTE_DIR="/home/user/server.com/path"
```

## Usage
See "Run the scraper" above.

### Show the connected account
```bash
wine 'C:\Python311\python.exe' mt5_ohlcv_exporter.py --show-account
```
Prints the `login`, `server` and `company` of the account the running terminal is
connected to, then exits without scraping or uploading (read-only; no login
is performed). Use the printed `server` as the exact `match.server` value for
future broker matching. Exits non-zero if the terminal is not connected.

Symbols, timeframes (`M1, M5, M15, M30, H1, H4, Daily, Weekly, Monthly`) and the
number of bars are set at the top of `main()`. Files are named
`<SYMBOL><TIMEFRAME>_<YYYYmmddHHMMSS>.csv`.
