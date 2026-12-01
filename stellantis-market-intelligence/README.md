# Stellantis Market Impact Intelligence

Market and corporate research prototype centered on Stellantis (STLA). Market data is stored
from periodic ingestion; dashboard values are not real-time quotes.

> This is a market/corporate intelligence research tool, **not financial advice**.
> Its optional prediction and paper-trading experiment is hypothetical and does not
> place orders or recommend investments.

## Features

### Core Analytics
- **Event Detection**: Automatically detects significant STLA market movements
- **Market Context**: Compares STLA movements against market and sector benchmarks
- **Correlation Analysis**: Statistical relationships between STLA and other companies
- **Event Studies**: Analyzes company reactions around STLA events
- **Abnormal Returns**: Calculates market-adjusted and sector-adjusted returns
- **Prediction Research**: Tests event-based models and cost-aware paper strategies
  against market and stock benchmarks, with chronological holdout diagnostics

### Relationship Intelligence
- **Corporate Graph**: NetworkX-based knowledge graph of business relationships
- **Supply Chain Analysis**: First, second, and third-order exposure tracking
- **Evidence-Based**: Every relationship backed by documented sources
- **Exposure Scoring**: Quantifies ecosystem exposure to STLA events

### AI & RAG
- **Document Search**: TF-IDF retrieval over locally indexed document chunks
- **AI Synthesis**: Optional Groq-hosted analysis with source attribution
- **Event Similarity**: Find historical events similar to current ones
- **Investigation Agent**: Automated analysis workflow for new events

### Professional Dashboards
- **Executive Overview**: High-level event summary and ecosystem status
- **Event Explorer**: Browse and analyze all detected events
- **Impact Analysis**: Detailed view of affected companies
- **Ecosystem Graph**: Interactive visualization of relationships
- **Business Reports**: Comprehensive event reports (JSON/text)

### Flask API
- **RESTful API**: Flask backend with JSON responses
- **Health Checks**: Basic and detailed system status endpoints
- **Metrics**: Prometheus-compatible monitoring
- **Error Handling**: Graceful degradation with structured errors
- **Security**: Optional authenticated sessions, CSRF, bearer access, rate limits, and dependency audits; not independently security-audited

## Tech Stack

- **Data**: Pandas/Polars, PyArrow, DuckDB, Parquet
- **Market Data**: yfinance (free/public)
- **Analytics**: NumPy, SciPy, Statsmodels, Scikit-learn
- **Graph**: NetworkX
- **Vector Search**: FAISS
- **Text features**: scikit-learn TF-IDF (not neural embeddings)
- **LLM**: Optional Groq-hosted API (cloud)
- **Backend**: Flask with Gunicorn/Waitress
- **Frontend**: Server-rendered HTML with vanilla JS/CSS
- **Monitoring**: Prometheus metrics

## Quick Start

### Prerequisites

- Python 3.11+ (3.11.5 or later recommended)
- [uv](https://docs.astral.sh/uv/) package manager
- Groq API key (optional, for AI features)

Python 3.11.0-3.11.4 remain supported for compatibility, but resolve Soup Sieve
2.10, which has known vulnerabilities (CVE-2026-126190, CVE-2026-126191, and
CVE-2026-126193). Patched Soup Sieve 4.x requires Python 3.11.5 or later. Use
3.11.5+ for a clean dependency audit; CI runs on Python 3.11.5.

### Installation

1. Clone the repository
2. Install dependencies:
```bash
uv sync
```

3. Create `.env` file (copy from `.env.example`):
```bash
cp .env.example .env
```

4. Initialize database:
```bash
uv run python -m storage.load_companies
```

### Data Pipeline

Run all commands from the `stellantis-market-intelligence` directory. For an
initial or offline CLI refresh, stop the web server first: DuckDB does not allow
an independent writer process while the server holds the warehouse open.
Once running, use **System Status > Refresh Data** instead. It executes the same
pipeline safely inside the server process, with overlap prevention and job history.

```bash
uv run python -m ingestion.pipeline --full --days 365
```

This loads the configured companies and documented relationships, ingests daily
prices for every company **and both benchmarks**, fetches the enabled RSS/Atom feeds,
computes daily features and correlations, detects events, runs event studies,
enriches catalysts, generates historical fingerprints, and rebuilds search.
It does not require an LLM API key.

For subsequent daily refreshes, the default downloads overlap the latest stored
prices by seven calendar days and upsert without duplicating rows:

```bash
uv run python -m ingestion.pipeline
uv run python -m ingestion.pipeline --check-only
```

`--full` re-downloads the entire requested window, including historical price
revisions. Use it periodically or when increasing the lookback. Downloads use
completed days only; the current trading day is excluded.

The refresh returns exit code **0 only when all stages and readiness checks pass**.
Failures retain existing data, are recorded per stage, and return a nonzero exit
code. The atomic report is `data/reports/pipeline-latest.json`. A lock beside the
warehouse prevents overlapping pipeline runs. After an interrupted run, remove a
leftover `.pipeline.lock` only after verifying no refresh process is running.

Readiness requires at least 60 daily rows per configured ticker, prices no older
than seven calendar days, matching feature coverage, valid OHLCV rows, usable
company correlations, recent Stellantis news/filings, a relationship graph, and a
search corpus. `/api/health/ready` returns **503** for missing/stale data and **200**
when ready; `/api/health` remains a process-liveness check. Detailed data issues
and coverage are available at `/api/health/detailed`.

External providers can fail or change access terms. Only enabled, configured
sources are fetched; no synthetic prices, fabricated relationships, or invented
catalysts are used to conceal gaps. Market holidays, unconfirmed catalysts, and
future event-study windows can legitimately have no observation. Optional AI
answers additionally require a working Groq key and available model.

## Event Prediction and Backtesting

### Response to peer feedback

The research workflow adds a five-session prediction target, compares decision
tree, random forest, and logistic regression models, and evaluates paper-trading
strategies against market benchmarks. The original holdout and a longer
walk-forward experiment are described below. Neither shows a reliable advantage
over the benchmark; the separate rubric point for benchmark outperformance remains
unmet.

### Problem and data sources

After an unusually large movement or volume event in the US-listed STLA stock,
can information available at that day's close help predict whether the next five
trading sessions will end above the next session's opening price? This is a
different problem from ranking a broad universe of large stocks: it studies
STLA-specific events and is intended for offline research, not live trading.

- **Market prices:** yfinance daily OHLCV and adjusted close for STLA, the S&P 500
  price index (`^GSPC`), and the global automotive ETF (`CARZ`). Adjusted open is
  estimated as open multiplied by adjusted close / close.
- **Independent source:** SEC EDGAR Atom feeds provide issuer filings and other
  corporate context; configured feeds and availability are in `config/sources.yaml`.
  The existing event dashboard can show these filings, but **the prediction model
  does not use SEC/news content or news-derived classifications**: historical
  point-in-time availability has not been established.
- **Storage:** the pipeline incrementally upserts prices and stores events and
  filings in local, Git-ignored DuckDB. Some older backup artifacts are already
  tracked; review backup storage before sharing the repository. Provider history,
  revisions, licensing, and exchange-session coverage can affect reproducibility.

The existing detector flags an STLA day when at least one configured return, price
z-score, volatility-adjusted return, or abnormal-volume rule fires. Each event is
joined to one feature row. `TO_PREDICT` is `target`: 1 when the adjusted close on
the fifth following session exceeds the adjusted open on the first following
session, otherwise 0. An incomplete future window has no label.

### Feature set

The 31 model features below use the event day or earlier; all are numeric, including
the 0/1 indicators. Trailing windows count trading sessions. Missing values are
imputed using training data within each validation fold. Training-only target
rates, correlations, and missing counts are in the report.

| Features | Description |
|---|---|
| `event_return`, `absolute_event_return`, `negative_event` | Adjusted daily return, its magnitude, and indicator for a negative return. |
| `event_price_zscore`, `event_volume_zscore`, `event_volatility` | Stored trailing price and volume z-scores and daily-return volatility. |
| `event_combined_score` | Fraction of the four event-detection rules that fired. |
| `trigger_absolute_return`, `trigger_zscore`, `trigger_volatility_adjusted`, `trigger_abnormal_volume` | Separate indicators for each triggered event rule. |
| `intraday_return`, `overnight_gap` | Event-day close/open return and adjusted open relative to the prior adjusted close. |
| `intraday_range`, `close_position` | High-low range divided by close and position of close within the range. |
| `return_5`, `return_20` | Adjusted five- and 20-session returns. |
| `volatility_5`, `volatility_20` | Standard deviations of the last five and 20 adjusted daily returns. |
| `price_vs_mean_20`, `drawdown_20` | Adjusted close relative to its trailing 20-session mean and peak. |
| `volume_change`, `relative_volume_20`, `volume_trend_5_20` | Volume change from the prior session, relative to its 20-session mean, and five-/20-session mean ratio minus one. |
| `market_return`, `market_return_5` | Same-day and trailing five-session market-index returns. |
| `sector_return`, `sector_return_5` | Same-day and trailing five-session automotive ETF returns. |
| `relative_market_return` | STLA event-day return minus market return. |
| `month_sin`, `month_cos` | Cyclical sine and cosine encodings of the event month. |

### Validation and simulations

Completed events are sorted chronologically. The last 25% (at least four) are
held out; training outcomes overlapping the first holdout event are purged.
Expanding validation folds also purge overlapping outcomes and fit imputation
inside each fold. A decision tree, random forest, and logistic regression are
tuned on those folds; the lowest training-fold Brier score selects the model
before the holdout is examined. The report compares accuracy, precision, recall,
Brier score and, where defined, ROC AUC with training-base-rate and always-positive
baselines. It includes held-out errors by event direction and month.

Two strategies enter at the following session's adjusted open and exit at the
fifth session's adjusted close. Both reinvest gains, allow at most one position,
and assume a 10-basis-point cost on each trade side:

1. **All events:** invest all available capital for each eligible event.
2. **Probability-sized:** skip probabilities below 0.55, invest 50% from 0.55
   to below 0.65, and 100% at 0.65 or higher.

Overlapping entries are skipped; uninvested capital earns zero. The same window
is compared with STLA buy-and-hold (including entry/exit costs) and the configured
S&P 500 **price index** (a non-investable, no-dividend, no-cost reference). The
report includes vectorized per-event returns, exact daily equity, trades, total
return, CAGR, zero-risk-free Sharpe, maximum drawdown, and a 21-session rolling
return when enough observations exist.

### Reproduce

From the project directory, with the web server stopped:

```bash
uv sync --frozen
uv run --env-file .env python -m ingestion.pipeline --full --days 1825 --research
```

The first run downloads data and may take time or fail when providers restrict
access. The optional research stage requires successful STLA, market and sector
price ingestion, STLA features and event detection. To re-run only the experiment
on an existing warehouse:

```bash
uv run --env-file .env python -m analytics.prediction_research
```

The resulting `data/reports/prediction-research-latest.json` is available on the
**Prediction Research** dashboard and at `GET /api/research`. This dashboard
shows the original holdout experiment, not the separate walk-forward report
described below. The CLI accepts
`--db-path`, `--output`, `--capital`, and `--fee-bps`. The dashboard reads the
default report path. To run interactively, open `research_workflow.ipynb` in VS
Code, select the project's `.venv` kernel, and run its cells. The optional download
cell is disabled by default; even a research-only run opens the warehouse for
schema initialization, so keep the independent web server stopped.

To include research in scheduled in-process refreshes, set
`ENABLE_SCHEDULER=true` and `ENABLE_PREDICTION_RESEARCH=true` in `.env`, then
restart the server. If no event exists on the latest stored day, the report says
`no_event`; data more than seven calendar days old is marked stale and does not
show a current hypothetical allocation. Failed research is marked unavailable
rather than presenting an old result as current. See [DEPLOYMENT.md](DEPLOYMENT.md)
for scheduling, failures, and DuckDB locking.

### Preliminary findings and limitations

One local snapshot generated on 2026-12-01 had 4,229 stored price rows and 26 STLA
events: 16 training events, two purged events and six held out. The selected tree
achieved 50% holdout accuracy versus 33% for the training-base-rate baseline and
67% for always-positive. It missed three of the four positive outcomes; precision
was 100% on only one predicted positive. These counts are too small for a reliable
claim, and nine earlier outcome windows could not be cross-checked against market
sessions because benchmark history was shorter.

For 2026-09-22 through 2026-10-09, the all-events strategy returned **-4.42%**
(two trades), the probability-sized strategy **+0.47%** (one trade), and the
S&P 500 price index **+0.52%**. Probability-sized max drawdown was -2.10% versus
-1.53% for the index. Annualized CAGRs were 10.53% and 11.89%, respectively, but
annualizing this 17-calendar-day window is not meaningful evidence of sustained
performance. The probability strategy did not beat the index in this snapshot.
Results change with provider data, configuration and refresh date; exact
reproduction requires the same archived warehouse.

The data is not a million-record dataset, model probabilities are uncalibrated,
and historical data revisions, changing event rules, a small holdout, uncertain
session completeness and repeated experimentation can bias findings. Adjusted
OHLC approximates total returns; the index omits dividends. Taxes, spreads,
slippage, financing, market impact and actual fills are not modeled. Extending
coverage and collecting a larger untouched future holdout should precede any
conclusions. There is no broker integration or demonstrated exceptional profitability.

### Walk-forward test against SPY

For a broader historical comparison,
[analytics/walk_forward.py](analytics/walk_forward.py) records the settings
specified locally before its first run and publishes a SHA-256 hash of that
settings dictionary. The hash does not cover the separate event-rule
configuration, model code, or input data. The protocol was not independently
preregistered, and the historical period overlaps the earlier holdout; the
results are retrospective rather than a fresh untouched final holdout. The
specified rules are:

- **Data:** STLA (FCAU before 2021), ^GSPC, CARZ and SPY daily prices from
  2014-10-13, the first NYSE session with real volume.
- **Events:** the project's [event rules](config/event_rules.yaml) applied to
  adjusted closes, so dividends do not create events. The 31 features are the
  same as above.
- **Targets:** absolute direction, as above, and whether the STLA trade beats
  SPY over the same open-to-close window.
- **Walk-forward:** models are refit every year from 2017. Each refit trains
  only on outcomes known before the first test event and selects its model by
  purged inner-fold Brier score.
- **Strategies:** `sim1` and `sim2` as above, plus `sim3`, the SPY overlay. It
  holds SPY and switches fully into STLA for five sessions when the
  relative-return probability is at least 0.55. All trades cost 10 bps per side,
  including both legs of each switch.
- **Benchmark:** SPY buy-and-hold total return over the same sessions, with the
  same costs.
- **Historical criteria, specified before this run:** the overlay's CAGR must
  exceed SPY's, the one-sided t-test of per-switch excess return must give
  p < 0.05, and at least 30 switches must execute. The t-test assumes
  independent switch returns, which market regimes may violate. The report's
  `historical_criteria_met` field checks these thresholds; even a passing result
  would not prove a persistent future edge.

```bash
uv run --env-file .env python -m analytics.walk_forward --backfill   # first run downloads ~12 years
uv run --env-file .env python -m analytics.walk_forward              # re-run on stored data
```

The separate report is written to `data/reports/walk-forward-latest.json`; it is
not displayed on the Prediction Research dashboard.

**Result (run 2026-12-01, protocol hash `7c87bed1…`): outperformance was not
demonstrated.** The run used 12,204 price rows and 562 detected events, of which
559 had complete outcomes. 464 events were out of sample (2017-01-04 to
2026-11-30).

| Strategy (out of sample) | CAGR | Total return | Sharpe | Max drawdown |
|---|---|---|---|---|
| sim1 all events (cash otherwise) | -8.2% | -57.1% | -0.16 | -79.6% |
| sim2 probability-sized (cash otherwise) | -0.5% | -4.6% | 0.02 | -33.1% |
| sim3 SPY overlay | 11.6% | 195.7% | 0.62 | -45.4% |
| **SPY buy-and-hold** | **14.4%** | **277.4%** | **0.83** | **-33.7%** |

- **Model skill:** pooled out-of-sample ROC AUC was 0.51 for direction and 0.49
  for relative return. Accuracy was 48.7% and 48.3%, respectively, compared
  with 51.9% and 53.0% for an always-negative baseline. The yearly AUC of the
  relative model ranged from 0.34 to 0.76 with no consistent edge, and its Brier
  score beat a training-base-rate forecast in 5 of 10 years.
- **Overlay switches:** 49 switches lost 0.39% on average versus staying in SPY.
  Only 41% beat SPY (t = -0.57, one-sided p = 0.72). The overlay beat SPY in 2017
  and 2022, matched it in 2020 and 2023, and trailed it in the other years.
- **Interpretation:** this experiment did not find a reliable predictive edge
  from the tested price, volume, and benchmark features. The positive overlay
  CAGR reflects substantial time in SPY; switching to STLA underperformed
  staying in SPY on average.
- **Next experiment:** consider a different information source, such as
  timestamped filing or earnings surprises, peer reactions or options-implied
  moves. It should be registered as a new protocol and judged on data after its
  registration date. Re-tuning on 2017–2026 after seeing this result would be
  overfitting, and any such tests should be reported alongside this one.

### Operations and Evidence

- **System Status** shows maintenance history, feed outcomes, and per-ticker quality.
	Enable the in-process scheduler with `ENABLE_SCHEDULER=true`; the default daily
	refresh is 06:00 UTC (`REFRESH_UTC_HOUR` / `REFRESH_UTC_MINUTE`). The app must remain running.
- Refreshes automatically create checksummed warehouse/index backups. **Create Backup**
	makes an additional snapshot. Failed/degraded jobs append `data/reports/alerts.jsonl`;
	`ALERT_WEBHOOK_URL` optionally delivers an HTTPS notification.
- Reference-session gaps are comparisons against another stored listing/benchmark,
	not exchange-calendar-certified missing sessions. Future study windows and entities
	without tracked listings are distinguished from missing observations.
- Event detail includes linked publications, actual benchmark/peer returns, and
	event-window coverage. Publication proximity is an association, not proof of cause.
- Relationships retain source URLs, evidence dates, review dates, and review states.
	Historical partnership announcements do not establish all current commercial scope.
- Chat and investigation synthesis reject missing/out-of-range numeric source references.
	This verifies reference bounds, not whether every generated sentence follows from its citation.
	Search generations are published atomically so a failed rebuild preserves the prior index.

See [DEPLOYMENT.md](DEPLOYMENT.md) for authentication, HTTPS, backup/restore drills,
single-process hosting, alerts, and operational limits.

### Development

Run development server:
```bash
uv run flask --app api.main:create_app run --debug
```

Access at: http://localhost:5000

### Production

First run `uv run python -m scripts.configure_security` directly in your local
terminal to configure the login password hash and session secret. Production
startup refuses missing credentials. Use HTTPS through a trusted reverse proxy;
never expose the development server. Passwords and API keys must not be sent in chat.

#### Linux/Mac
```bash
chmod +x start_production.sh
./start_production.sh
```

#### Windows (PowerShell)
```powershell
.\start_production.ps1
```

Or manually with Gunicorn:
```bash
uv run gunicorn --config gunicorn.conf.py wsgi:application
```

Or manually with Waitress (Windows-friendly):
```bash
uv run --env-file .env waitress-serve --host=127.0.0.1 --port=8000 --threads=8 wsgi:application
```

## API Endpoints

### Health & Monitoring
- `GET /api/health` - Basic health check
- `GET /api/health/detailed` - Detailed component status
- `GET /metrics` - Prometheus metrics

### Companies
- `GET /api/companies` - List all companies
- `GET /api/companies/{ticker}` - Get company details

### Events
- `GET /api/events` - List all STLA events
- `GET /api/events/{event_id}` - Get event details
- `GET /api/events/{event_id}/impact` - Get affected companies
- `GET /api/events/{event_id}/timeline` - Publications, peer prices, and study-window coverage

### Maintenance
- `GET /api/maintenance` - Current job, schedule, history, feed outcomes
- `POST /api/maintenance/refresh` - Queue the complete refresh (202, or 409 if busy)
- `POST /api/maintenance/backup` - Queue a verified backup (202, or 409 if busy)

### Relationships
- `GET /api/relationships` - List all relationships
- `GET /api/relationships/{company}` - Get company relationships
- `GET /api/network` - Get full network graph

### Reports
- `GET /api/reports/event/{event_id}` - Generate event report
- `GET /api/reports/event/{event_id}?format=text` - Text format report
- `GET /api/research` - Latest prediction, diagnostic, and paper-backtest report

### Market Data
- `GET /api/prices/{ticker}` - Get price data

### AI & Search
- `POST /api/investigate` - Run AI investigation
- `POST /api/search` - TF-IDF document retrieval

## Configuration

### Environment Variables

```bash
# Database
DUCKDB_PATH=data/warehouse/market.duckdb

# Logging
LOG_LEVEL=INFO

# Groq API (for AI features)
GROQ_API_KEY=your_key_here
GROQ_MODEL=openai/gpt-oss-20b

# Production server
PORT=8000
GUNICORN_WORKERS=1
# Configure SECRET_KEY and AUTH_PASSWORD_HASH with scripts.configure_security
ENABLE_SCHEDULER=true
ENABLE_PREDICTION_RESEARCH=false

# Flask environment
FLASK_ENV=production
```

### Company Universe

Edit `config/companies.yaml` to add/remove companies from the universe.

### Relationship Evidence

Edit `config/relationships.yaml` to document business relationships with evidence.

### Event Rules

Edit `config/event_rules.yaml` to configure event detection thresholds.

## Testing

Run all tests:
```bash
uv run pytest
```

Run specific test file:
```bash
uv run pytest tests/unit/test_companies.py -v
```

With coverage:
```bash
uv run pytest --cov=. --cov-report=html
```

## Project Structure

```
stellantis-market-intelligence/
├── ai/                    # AI, RAG, and embeddings
├── analytics/             # Return, correlation, event studies, prediction and backtesting
├── api/                   # Flask API routes and services
├── config/                # YAML configuration files
├── dashboard/             # Server-rendered HTML dashboards
├── data/                  # Data storage (raw, processed, warehouse)
├── events/                # Event detection and classification
├── ingestion/             # Market data and news ingestion
├── relationships/         # Corporate graph and supply chain
├── reports/               # Business report generation
├── storage/               # DuckDB and data persistence
├── tests/                 # Unit and integration tests
├── research_workflow.ipynb # End-to-end research notebook
├── logs/                  # Application logs
├── wsgi.py                # Production WSGI entry point
├── gunicorn.conf.py       # Gunicorn configuration
└── start_production.*     # Production startup scripts
```

## Implementation Status

This is a working prototype, not a production-certified system. Several phases have code but
limited real data or incomplete end-to-end validation. See [PROJECT_AUDIT.md](PROJECT_AUDIT.md)
for the phase-by-phase status, known data gaps, and current remediation notes. The chosen
implementation uses Flask, Groq-hosted synthesis, and TF-IDF; these are documented deviations
from the original FastAPI/local-LLM plan.

## Monitoring

### Logs

Logs are written to the `logs/` directory:
- `app.log` - Application logs (rotating, 10MB max)
- `error.log` - Error logs only (daily rotation)
- `access.log` - HTTP access logs (rotating, 10MB max)

### Metrics

Prometheus metrics available at `/metrics`:
- `http_requests_total` - Total HTTP requests by method, endpoint, status
- `http_request_duration_seconds` - Request duration histogram

## Security

Current safeguards include request-size limits, HttpOnly/SameSite session cookies, baseline
security headers, and structured server errors. The application has not received a security
audit or deployment certification; see [PRODUCTION_READY.md](PRODUCTION_READY.md) for the current
readiness assessment.

## Performance

Implemented runtime features:
- Response compression (gzip)
- Simple caching (5-minute default)
- Configurable WSGI server entry points

## Troubleshooting

### Database Connection Issues
```bash
# Verify database exists
uv run python -c "from storage.duckdb import get_connection; print(get_connection())"

# Reinitialize if needed
uv run python -m storage.load_companies
```

### Missing Dependencies
```bash
# Resync dependencies
uv sync --frozen
```

### Port Already in Use
```bash
# Change port
export PORT=8080
./start_production.sh
```

### Logs Not Appearing
```bash
# Ensure logs directory exists and is writable
mkdir -p logs
chmod 755 logs
```

## License

Proprietary - Market Intelligence Research Tool

## Disclaimer

This application is a market intelligence and corporate research tool only. It is **NOT**:
- An investment recommendation system
- A live trading or broker-order system
- Financial advice

Model predictions and hypothetical trades are for research and informational purposes only.
