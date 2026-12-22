# StoxLens

[![CI](https://github.com/adampharrels/StoxLens/actions/workflows/ci.yml/badge.svg)](https://github.com/adampharrels/StoxLens/actions/workflows/ci.yml)

StoxLens is a daily watchlist triage tool for investors and student analysts. It helps users review a stock watchlist faster by ranking which tickers need attention, explaining what changed, and connecting alerts back to the user's own watch notes.

The app is built as an internal analyst tool, not a marketing site. The frontend is Next.js and Tailwind CSS. The backend is FastAPI, pandas, SQLAlchemy, Alpha Vantage market data, Yahoo Finance fallback endpoints, deterministic triage rules, and optional Anthropic brief generation.

## Screenshots

![Today triage with watch notes](frontend/public/screenshots/today-triage.png)

![Watchlist notes form](frontend/public/screenshots/watchlist-notes.png)

![Research candle chart](frontend/public/screenshots/research-candles.png)

## Features

- CRUD watchlist for saved tickers
- Watch notes for each stock: watch reason, main risk, and what would change your mind
- Today page that ranks watchlist stocks by attention urgency
- Saved triage snapshots that compare the latest check against the previous check
- "What changed since last check" summaries for score, severity, moving-average status, and new trigger reasons
- Saved daily price history fetched from Alpha Vantage when configured
- Live minute candlestick chart through an Alpaca WebSocket backend proxy
- Optional Kafka streaming pipeline: one Alpaca connection fanned out to a minute-bar store, intraday alerts and the live chart
- Optional Amazon S3 archive: every minute bar kept as date-partitioned Parquet, queryable with Athena
- Momentum, trend, volatility, drawdown, RSI, and volume-trend signals
- News-aware triage using Alpha Vantage news sentiment plus deterministic relevance rules
- Optional structured research brief generation
- Compare table across multiple tickers
- Reports list for generated briefs
- Docker Compose setup with PostgreSQL
- Local development mode without requiring SQLite or Postgres

## Project Structure

```text
backend/
  app/
    api/routes/        FastAPI route handlers
    services/          market data, signals, LLM, reports
    streaming/         Kafka ingestor, consumers, alert processor, S3 archiver, replay tool
    db/                SQLAlchemy models and session setup
    schemas/           Pydantic response models
  requirements.txt

frontend/
  app/                 Next.js app routes
  components/          UI components
  lib/                 API client, types, format helpers
  package.json

docker-compose.yml
```

## Run With Docker

```bash
docker compose up --build
```

Then open:

```text
http://localhost:3000
```

Backend API:

```text
http://localhost:8000
```

## Run Locally

Start the backend:

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The backend automatically loads the root `.env` file.

Start the frontend in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open:

```text
http://localhost:3000
```

## Environment Variables

Optional AI brief generation:

```bash
export ANTHROPIC_API_KEY=your_key_here
```

Recommended market data provider:

```bash
export ALPHAVANTAGE_API_KEY=your_key_here
```

The same Alpha Vantage key is also used for optional news-aware triage. If no key is set, StoxLens still ranks watchlist tickers from price and technical signals; news reasons simply remain empty.

By default, StoxLens requests Alpha Vantage `TIME_SERIES_DAILY` with `outputsize=compact`, which works with free keys but returns a shorter history window. If you have a premium plan, set:

```bash
export ALPHAVANTAGE_OUTPUTSIZE=full
```

The API never returns fake prices. If the configured provider cannot return enough price history, StoxLens returns the provider/validation message.

Optional live candle streaming:

```bash
export ALPACA_API_KEY_ID=your_key_id_here
export ALPACA_API_SECRET_KEY=your_secret_here
export ALPACA_DATA_FEED=iex
```

The frontend connects to the StoxLens backend at `/ws/candles`; the backend authenticates with Alpaca and forwards live minute bars. Free Alpaca market data uses the IEX feed, so the live candle panel labels the source separately from historical daily prices.

Optional database URL:

```bash
export DATABASE_URL=postgresql://stoxlens:stoxlens@localhost:5432/stoxlens
```

If `DATABASE_URL` is not set, the backend uses in-memory storage for local development. That means saved research checks, generated reports, and chart candles reset when the backend restarts.

## Ticker Format

StoxLens uses Alpha Vantage when `ALPHAVANTAGE_API_KEY` is configured. If no Alpha Vantage key is set, it falls back to Yahoo Finance HTTP endpoints.

US tickers usually have no suffix:

```text
AAPL
MSFT
IBM
```

Alpha Vantage uses exchange suffixes for many international symbols. StoxLens attempts to normalize common Yahoo ASX symbols automatically:

```text
BHP.AX    entered in StoxLens -> BHP.AUS sent to Alpha Vantage
CBA.AX    entered in StoxLens -> CBA.AUS sent to Alpha Vantage
```

Other symbols are sent through unchanged:

```text
AAPL
MSFT
IBM
TSCO.LON
SHOP.TRT
```

Provider coverage still applies. If Alpha Vantage has no daily data for a normalized symbol, StoxLens falls back to Yahoo Finance for that request. For BHP specifically, Alpha Vantage may provide the US listing as `BHP` even when ASX `BHP.AX` is unavailable.

The market data provider code is in:

```text
backend/app/services/market_data.py
```

```python
requests.get("https://www.alphavantage.co/query", ...)
```

## Company Metadata

Company metadata uses Alpha Vantage `OVERVIEW` when `ALPHAVANTAGE_API_KEY` is configured. Without the key, metadata falls back to Yahoo Finance quote data.

```text
backend/app/services/market_data.py
```

```python
requests.get("https://www.alphavantage.co/query", ...)
```

If metadata is unavailable, StoxLens still uses the ticker as the display name. Price data is not faked: if the configured provider returns no price history, the API returns an error instead of generated sample data.

## API Endpoints

```text
GET  /health
GET  /api/chart/{ticker}
GET  /api/research/{ticker}
POST /api/research/{ticker}/run
POST /api/research/{ticker}/generate
GET  /api/reports
GET  /api/watchlist
POST /api/watchlist
PUT  /api/watchlist/{ticker}
DELETE /api/watchlist/{ticker}
GET  /api/compare
GET  /api/triage
POST /api/triage/run
GET  /api/news/{ticker}
GET  /api/valuation/{ticker}/inputs
POST /api/valuation/{ticker}/refresh
POST /api/valuation/{ticker}/dcf
POST /api/valuation/{ticker}/export
GET  /api/alerts/intraday
WS   /ws/candles?ticker={ticker}
```

## Research Snapshot Workflow

```text
1. Open /research/{ticker}
2. Frontend reads the latest saved research snapshot
3. If no snapshot exists, the page shows "No full check has been run yet"
4. Click Run Check to fetch historical data and recalculate signals
5. Backend saves daily candles, company metadata, and a signal snapshot
6. Later page loads read the saved snapshot without calling market-data providers
```

## Watchlist Triage Workflow

The practical workflow is:

```text
1. Add tickers and watch notes on /watchlist
2. Open /today
3. Today reads the latest saved triage snapshot without changing state
4. Run a new check when you want a fresh review
5. Backend loads the saved watchlist
6. Backend fetches recent price data for each ticker
7. Backend fetches recent price-relevant news when ALPHAVANTAGE_API_KEY is configured
8. StoxLens ranks tickers by attention score and explains the trigger reasons
9. The run saves a triage snapshot
10. The next run shows what changed since the previous saved check
```

Technical triggers include moving-average breaks, RSI extremes, volatility spikes, drawdown thresholds, abnormal volume, unusual daily moves, and weak data quality.

News triggers are deterministic keyword categories. Current API category values are:

```text
earnings, guidance, regulatory, m&a, analyst, capital return, management, product
```

These categories are implementation-owned and can be expanded or renamed as the backend classifier evolves.

The goal is not to predict price direction. The goal is to answer:

```text
Which watchlist stocks deserve attention today, and why?
```

## Streaming With Kafka

Optional. Without Kafka the app works exactly as described above.

Alpaca's free plan allows one live market-data connection, so a second live chart tab used to fail. With
streaming on, one ingestor holds that connection and publishes every bar to Kafka, and independent
consumers read the same stream:

```text
Alpaca ──(1 connection)──> ingestor ──> market.bars.1m (6 partitions, keyed by ticker, kept 7 days)
                                          ├─> bar-store        ──> Postgres minute_bars
                                          ├─> intraday-alerts  ──> alerts.intraday ──> alert-store ──> Postgres ──> Today page
                                          ├─> chart gateway    ──> any number of live chart tabs
                                          └─> s3-archiver      ──> Amazon S3 (Parquet, kept after Kafka deletes)
              unreadable messages ──> market.bars.dlq
API (watchlist edits) ──> watchlist.tickers (compacted) ──> ingestor (reconnects for new tickers), chart gateway
```

| Topic | Key | Partitions | Retention | Written by |
| --- | --- | --- | --- | --- |
| `market.bars.1m` | ticker | 6 | 7 days | ingestor |
| `alerts.intraday` | ticker | 6 | 30 days | intraday-alerts |
| `market.bars.dlq` | original key | 1 | 30 days | any consumer |
| `watchlist.tickers` | `watchlist` (one key) | 1 | compacted: the newest snapshot is kept | API, after each watchlist change and at startup |

| Consumer | Group | What it does |
| --- | --- | --- |
| `app.streaming.bar_store` | `bar-store` | Upserts bars into `minute_bars` on (ticker, minute) |
| `app.streaming.alerts` | `intraday-alerts` | Keeps the last 30 bars per ticker in memory, split by partition: when Kafka assigns it a partition it rebuilds that partition's state from Kafka, and drops it when the partition moves away. Flags volume spikes and abnormal one-minute moves |
| `app.streaming.alert_store` | `alert-store` | Inserts alerts into `intraday_alerts`, ignoring repeats by alert id |
| `app.streaming.archiver` | `s3-archiver` | Buffers bars per partition and writes them to S3 as Parquet, committing only after the upload (see [Archiving To Amazon S3](#archiving-to-amazon-s3)) |
| chart gateway (in the web server) | none | Reads every bar partition from the newest message and pushes bars to chart tabs; reads the watchlist to explain a ticker with no bars |

Delivery guarantees:

- Producers use `acks=all` and idempotence, so a retried send never writes a bar twice.
- Consumers commit offsets only after their batch is stored, so a crash means the batch is read again
  (at-least-once). Every write is idempotent on a natural key, so a second delivery changes nothing.
- A message that can never be read (bad JSON, unknown schema version) goes to `market.bars.dlq` with
  headers recording its source and the error, and the consumer moves on. A temporary failure such as the
  database being down stops the consumer without committing, and the restart retries the batch.
- The alert processor writes only to Kafka; `alert-store` turns the topic into a table. Writing to Kafka
  and Postgres from one process would risk the two disagreeing after a crash.

Scaling out: run more copies of a consumer and Kafka splits the 6 partitions between them (up to 6 copies
per group). The alert processor's state follows its partitions, so a copy that takes over a partition
rebuilds that partition's recent bars first instead of judging new bars against stale or empty memory.

Run it with Docker Compose:

```bash
KAFKA_BOOTSTRAP_SERVERS=kafka:9092 docker compose --profile streaming up --build
```

This adds Kafka (KRaft mode, no ZooKeeper), Kafka UI at http://localhost:8080 (topics, messages,
consumer-group lag), the ingestor and the three consumers. The ingestor streams the US tickers on the
watchlist and follows changes: the API publishes the watchlist to `watchlist.tickers` after each edit, and
the ingestor reconnects to Alpaca with the new tickers within seconds. `STREAM_TICKERS` pins a fixed list
instead; outside US market hours, set `ALPACA_DATA_FEED=test` and `STREAM_TICKERS=FAKEPACA` to use Alpaca's
always-on test stream.

To run the workers on your machine against the Compose broker, use `KAFKA_BOOTSTRAP_SERVERS=localhost:9094`
and start each with `python -m app.streaming.ingestor`, `python -m app.streaming.bar_store`,
`python -m app.streaming.alerts` and `python -m app.streaming.alert_store`. Like the web server, they read
the repo's `.env`; variables set in the shell take priority. `bar_store` and `alert_store` also need Postgres:
Compose sets `DATABASE_URL` only inside its containers, so set it in `.env` to a database your machine can
reach, such as `postgresql://stoxlens:stoxlens@localhost:5432/stoxlens`.

Without Docker, `scripts/kafka-local.sh` runs the same single-node Kafka on `localhost:9092`. It needs
Java 17 or newer, downloads Kafka into `~/kafka` on the first run (checksum-verified), and keeps messages
in `~/kafka/data`; delete that folder to start with no topics. Then, from `backend/`:

```bash
KAFKA_BOOTSTRAP_SERVERS=localhost:9092 ALPACA_DATA_FEED=test STREAM_TICKERS=FAKEPACA python -m app.streaming.ingestor
KAFKA_BOOTSTRAP_SERVERS=localhost:9092 python -m app.streaming.alerts
```

Replay: Kafka keeps messages after they are read, so a stopped consumer group can be rewound and will
re-process history when it restarts, for example to try new alert rules on last week's bars:

```bash
docker compose --profile streaming stop intraday-alerts
docker compose --profile streaming run --rm intraday-alerts \
  python -m app.streaming.replay --group intraday-alerts --since 2026-12-11T14:30:00Z
docker compose --profile streaming start intraday-alerts
```

Add `--dry-run` to see the new offsets without moving them, or use `--from-beginning`.

## Archiving To Amazon S3

Optional. Kafka deletes bars after 7 days and Postgres holds what the app needs, so the `s3-archiver`
consumer group keeps the full history in S3 as Parquet, where it is cheap to store and can be queried with
Athena or DuckDB (for example, to test a new alert rule on months of bars).

```text
s3://<bucket>/<prefix>/bars/date=2026-12-15/p005-00000000000000000120-00000000000000000479.parquet
                             └ UTC day      └ partition └ first offset      └ last offset
```

- **Batched.** Each partition's bars are buffered until the buffer is `ARCHIVE_FLUSH_SECONDS` old (default
  600) or holds `ARCHIVE_MAX_RECORDS` bars (default 10,000), then written as one file per UTC day. One object
  per bar would leave millions of tiny files that are slow and costly to query.
- **Committed after the upload.** The partition's offset is committed only once its files are in S3, so a
  crash or failed upload means the bars are read again, never lost.
- **Files are never replaced.** A file's name holds the day, partition and offset range of its rows, so the
  same name always means the same rows. A slow upload from a worker that has just lost its partition can
  land after the new owner's files, but it cannot overwrite them.
- **Retries can overlap.** A crash or rebalance between an upload and its commit means those bars are
  archived again in a file with a wider or narrower range. Every row stores `kafka_partition` and
  `kafka_offset`, so queries drop the repeats (the `stoxlens_bars_unique` view below does this).
- **Columns:** `ticker`, `minute` (UTC), `open`, `high`, `low`, `close`, `volume`, `trade_count`, `vwap`,
  `source`, `event_id`, `kafka_partition`, `kafka_offset`.

AWS setup (once):

1. Create a bucket in the S3 console (names are global, e.g. `stoxlens-<your-name>-market-data`), with
   "Block all public access" left on.
2. In IAM, create a user for the archiver (no console access) with only this policy, replacing `BUCKET`
   with your bucket and `stoxlens` with your `ARCHIVE_S3_PREFIX` if you changed it:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       { "Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::BUCKET" },
       { "Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"], "Resource": "arn:aws:s3:::BUCKET/stoxlens/*" }
     ]
   }
   ```

3. Create an access key for that user and put it in `.env` with the bucket and its region:
   `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `ARCHIVE_S3_BUCKET`.

Run it next to the other workers (it checks the bucket first and stops with one line if it cannot reach it):

```bash
# on your machine, from backend/ (ARCHIVE_FLUSH_SECONDS=60 shows files within a minute or two)
KAFKA_BOOTSTRAP_SERVERS=localhost:9092 ARCHIVE_FLUSH_SECONDS=60 python -m app.streaming.archiver
# or with Docker Compose
KAFKA_BOOTSTRAP_SERVERS=kafka:9092 docker compose --profile streaming --profile archive up --build
```

Query it with Athena. Replace `BUCKET`, and `stoxlens` in both locations with your `ARCHIVE_S3_PREFIX` if you
changed it; partition projection finds new days without a crawler:

```sql
CREATE EXTERNAL TABLE stoxlens_bars (
  ticker string, minute timestamp, open double, high double, low double, close double,
  volume bigint, trade_count bigint, vwap double, source string, event_id string,
  kafka_partition int, kafka_offset bigint
)
PARTITIONED BY (`date` string)
STORED AS PARQUET
LOCATION 's3://BUCKET/stoxlens/bars/'
TBLPROPERTIES (
  'projection.enabled' = 'true',
  'projection.date.type' = 'date',
  'projection.date.format' = 'yyyy-MM-dd',
  'projection.date.range' = '2026-01-01,NOW',
  'storage.location.template' = 's3://BUCKET/stoxlens/bars/date=${date}/'
);

-- One row per Kafka message, dropping copies from retried uploads. "date" is in the window's PARTITION BY so a
-- filter on it still reads only that day's files.
CREATE OR REPLACE VIEW stoxlens_bars_unique AS
SELECT ticker, minute, open, high, low, close, volume, trade_count, vwap, source, event_id,
       kafka_partition, kafka_offset, "date"
FROM (
  SELECT *, row_number() OVER (PARTITION BY "date", kafka_partition, kafka_offset) AS copy
  FROM stoxlens_bars
)
WHERE copy = 1;

SELECT ticker, count(*) AS bars, max(high) AS high, min(low) AS low
FROM stoxlens_bars_unique
WHERE "date" = '2026-12-15'
GROUP BY ticker;
```

## Testing And CI

Backend checks:

```bash
cd backend
ruff check .
mypy
python -m compileall app
python -m pytest --cov=app
```

CI fails if backend coverage drops below 65%.

Kafka integration tests in `backend/tests/integration` run against a real broker when
`KAFKA_TEST_BOOTSTRAP_SERVERS` is set (CI starts one as a service container), and are skipped otherwise:

```bash
KAFKA_TEST_BOOTSTRAP_SERVERS=localhost:9094 python -m pytest tests/integration
```

Frontend checks:

```bash
cd frontend
npm run lint
npm run type-check
npm test
npm run build
```

GitHub Actions runs these checks on every push and pull request.

## Troubleshooting

If the frontend says:

```text
Backend unavailable. Start the FastAPI service on port 8000 to load live data.
```

Start the backend:

```bash
cd backend
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Check the backend:

```bash
curl http://127.0.0.1:8000/health
```

Expected response:

```json
{"status":"ok"}
```

If port `8000` is already in use, stop the existing process or run the backend on another port and update:

```bash
NEXT_PUBLIC_API_URL=http://localhost:8001
SERVER_API_URL=http://localhost:8001
```

for the frontend.

When running with Docker Compose, `NEXT_PUBLIC_API_URL` should stay browser-facing, for example `http://localhost:8000`. Server-rendered Next.js pages use `SERVER_API_URL=http://backend:8000` so the frontend container can reach the backend container over Docker's internal network.
