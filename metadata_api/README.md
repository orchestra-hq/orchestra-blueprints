# Orchestra Metadata -> dlt -> Warehouse

Load Orchestra metadata (pipeline runs, task runs, operations, assets, incidents and agent token usage) into your warehouse with dlt. A [templated pipeline is available to get started](https://app.getorchestra.io/ai-agents/workflows).

## Setup

1. Copy this `metadata_api` folder to your repo. You need the `.dlt` folder, `requirements.txt`, `run.py`, and `orchestra_pipeline.yaml` if you import the example pipeline.
2. Create a [Python connection](https://docs.getorchestra.io/docs/integrations/python/) to run the script. In Orchestra it calls the API with the `ORCHESTRA_API_KEY` every Python task receives, so it needs no API token of its own.
3. Give the script your warehouse credentials, in one of two ways (see [Warehouse credentials](#warehouse-credentials)):
   - **Linked connection:** link your existing warehouse connection to the Python connection.
   - **Secrets:** add dlt's `DESTINATION__<WAREHOUSE>__CREDENTIALS__*` variables to the Python connection's secrets.
4. Import `orchestra_pipeline.yaml`, or create a pipeline with a Python task that runs `python run.py <warehouse>` with `pip install -r requirements.txt` as the build command. Run it at least daily (the example runs at 5am UTC): see [What each run loads](#what-each-run-loads).

## Usage

```bash
python run.py <warehouse> [--schema SCHEMA] [--backfill-days DAYS]
```

| Argument | Default | Description |
| --- | --- | --- |
| `warehouse` | (required) | `snowflake`, `bigquery`, `mssql` (SQL Server) or `motherduck`. Any other [dlt destination](https://dlthub.com/docs/dlt-ecosystem/destinations/) works with secrets, once it is added to the `dlt[...]` extras in `requirements.txt`. |
| `--schema` | `orchestra_metadata_app` | Schema to load into (dataset in BigQuery). It is created if it does not exist, in the database (BigQuery project) of the credentials. |
| `--backfill-days` | `0` | Days of history to load before the standard load. See [Backfilling history](#backfilling-history). |

`orchestra_pipeline.yaml` exposes these as pipeline inputs, which you can set when triggering a run:

| Input | Default | Passed to |
| --- | --- | --- |
| `warehouse` | `snowflake` | `warehouse`, and picks which data-quality test runs |
| `schema` | `orchestra_metadata_app` | `--schema`, and the schema the data-quality test queries |
| `backfill_days` | `0` | `--backfill-days` |

The data-quality tests (Snowflake and BigQuery only) check that `pipeline_runs` has rows. They run on your default connection for that warehouse. Remove the task group if you do not need it.

Environment variables the script reads:

| Variable | Description |
| --- | --- |
| `ORCHESTRA_API_KEY` | Set by Orchestra in every Python task, and used to call the Orchestra API. |
| `ORCHESTRA_API_TOKEN` | Optional. An Orchestra API token to use instead, for example when running outside Orchestra. `agent_token_usage` needs one with permission to view account settings. |
| `<INTEGRATION>__<CONNECTION_ID>__<FIELD>` | Set by Orchestra for a linked connection. You do not set these yourself. |
| `DESTINATION__<WAREHOUSE>__CREDENTIALS__*` | dlt's warehouse credentials, used when no connection for that warehouse is linked. |

Any other dlt setting can be set as an environment variable on the Python task too, for example `RUNTIME__LOG_LEVEL=INFO` (`.dlt/config.toml` sets `DEBUG`). See [dlt's configuration docs](https://dlthub.com/docs/general-usage/credentials/setup).

## Warehouse credentials

### Linked connection

Link your warehouse connection to the Python connection under **Linked connections**. Orchestra then sets its credentials as environment variables in every task that uses the Python connection, and the script reads them, so nothing is copied into secrets. Link one connection per warehouse: the script stops if it finds several for the warehouse it is loading into.

| `warehouse` | Linked connection | Fields used |
| --- | --- | --- |
| `snowflake` | Snowflake | Account, user, password or private key (and passphrase), role, warehouse, database |
| `bigquery` | BigQuery | Service account JSON, location |
| `mssql` | SQL Server | Server, port, database, user, password. Username/password authentication only. |
| `motherduck` | MotherDuck | Database name, access token |

The connection's own **Schema** field is not used: the data loads into `--schema`.

### Secrets

When no connection for the warehouse is linked, dlt reads its credentials from the Python connection's secrets. Examples:

Snowflake:

```json
{
    "DESTINATION__SNOWFLAKE__CREDENTIALS__DATABASE": "DATABASE_NAME",
    "DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD": "SOME_PASSWORD",
    "DESTINATION__SNOWFLAKE__CREDENTIALS__USERNAME": "USER_NAME",
    "DESTINATION__SNOWFLAKE__CREDENTIALS__HOST": "SNOWFLAKE_ACCOUNT_IDENTIFIER",
    "DESTINATION__SNOWFLAKE__CREDENTIALS__WAREHOUSE": "SOME_WAREHOUSE",
    "DESTINATION__SNOWFLAKE__CREDENTIALS__ROLE": "ROLE_NAME"
}
```

SQL Server (use `mssql` as the warehouse argument):

```json
{
    "DESTINATION__MSSQL__CREDENTIALS__DATABASE": "DATABASE_NAME",
    "DESTINATION__MSSQL__CREDENTIALS__USERNAME": "USER_NAME",
    "DESTINATION__MSSQL__CREDENTIALS__PASSWORD": "SOME_PASSWORD",
    "DESTINATION__MSSQL__CREDENTIALS__HOST": "your-server.database.windows.net",
    "DESTINATION__MSSQL__CREDENTIALS__PORT": "1433",
    "DESTINATION__MSSQL__CREDENTIALS__CONNECT_TIMEOUT": "15",
    "DESTINATION__MSSQL__CREDENTIALS__QUERY__TRUSTSERVERCERTIFICATE": "yes",
    "DESTINATION__MSSQL__CREDENTIALS__QUERY__ENCRYPT": "yes",
    "DESTINATION__MSSQL__CREDENTIALS__QUERY__LONGASMAX": "yes"
}
```

BigQuery:

```json
{
    "DESTINATION__BIGQUERY__LOCATION": "US",
    "DESTINATION__BIGQUERY__CREDENTIALS__PROJECT_ID": "your-gcp-project",
    "DESTINATION__BIGQUERY__CREDENTIALS__PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nALONGSTRING\n-----END PRIVATE KEY-----\n",
    "DESTINATION__BIGQUERY__CREDENTIALS__CLIENT_EMAIL": "your-service-account@your-gcp-project.iam.gserviceaccount.com"
}
```

MotherDuck:

```json
{
    "DESTINATION__MOTHERDUCK__CREDENTIALS": "md:///YOUR_DATABASE?motherduck_token=YOUR_MOTHERDUCK_TOKEN"
}
```

## What each run loads

Each run loads the `pipeline_runs`, `task_runs`, and `operations` that changed since the previous successful run, plus a full snapshot of `assets` and `incidents` (archived incidents included; merged incidents land in the `incidents__children` child table). It also loads `incident_events`, each incident's timeline: the first run loads every event, and later runs only read the events added since the previous successful run, for the incidents that changed since then. The first run loads the last 7 days. Operations are re-read for an extra day, because their cost figures are filled in after they first appear. The end of each run's window is kept in dlt's pipeline state in your destination, so this works even though every Orchestra task starts in a fresh container. A failed run does not move the window on, so the next run picks up where the last successful one ended.

Each run also loads `agent_token_usage`: one row per UTC day with the input and output tokens spent by agent sessions, summed across the whole account (the API does not split it by agent or session). A session's tokens count towards the day it was created, so the last two days are re-read each run. An `ORCHESTRA_API_TOKEN` of your own needs permission to view account settings to read it; without that, the table is skipped with a warning and the rest of the load carries on.

Pipeline runs and task runs are read only once, however often the pipeline is scheduled. Operations cost more to re-read on a frequent schedule, since every run re-reads their last day: hourly runs read each operation up to 24 times. Schedule it only as often as you need fresh data. If the pipeline does not succeed for more than 7 days, the next run loads the last 7 days only and prints a warning: fill the gap with `--backfill-days`.

## Backfilling history

To load older history, pass `--backfill-days`:

```bash
python run.py snowflake --backfill-days 90
```

This backfills the last 90 days of `pipeline_runs`/`task_runs`/`operations` before running the standard load, and loads `agent_token_usage` for the same period in one request (capped at 366 days). The Orchestra API caps each request's `time_from`/`time_to` window to 7 days (and `time_from` can't be earlier than 2023-01-01), so the script automatically chunks the backfill into consecutive 7-day requests. Every load uses `write_disposition="merge"`, so re-running a backfill (or the standard load) is safe and idempotent.

In `orchestra_pipeline.yaml` this is the `backfill_days` input: set it when triggering a run to backfill on demand.
