import argparse
import json
from datetime import datetime, timedelta, timezone

import dlt
from dlt.sources.helpers import requests
from dlt.sources.helpers.rest_client.paginators import PageNumberPaginator
from dlt.sources.rest_api import rest_api_resources, rest_api_source
from orchestra_sdk.linked_connections import (
    LinkedConnection,
    get_linked_connection,
    list_linked_connections,
)

# The Orchestra API caps time_from/time_to to a 7-day window per request, and
# time_from cannot be earlier than 2023-01-01.
MAX_BACKFILL_WINDOW_DAYS = 7
EARLIEST_BACKFILL_DATE = datetime(2023, 1, 1, tzinfo=timezone.utc)
TIME_FILTERED_RESOURCES = ("pipeline_runs", "task_runs", "operations")
# Re-read a few minutes before the previous run's cut-off, so a row committed
# just after that cut-off is not missed. The merge write disposition dedupes it.
WINDOW_OVERLAP = timedelta(minutes=5)
# The API filters pipeline runs and task runs on when they last changed, so a run
# that finishes later is picked up by the next load. It filters operations on when
# they were inserted, but cost figures are written onto an operation after that, so
# operations are re-read for a day.
OPERATIONS_LOOKBACK = timedelta(days=1)
ENGINE_API_URL = "https://app.getorchestra.io/api/engine/public"
AGENTS_API_URL = "https://app.getorchestra.io/api/ai/v1"
# The usage API counts a session's tokens towards the day it was created, so a
# session that keeps running adds tokens to past days: re-read the last few.
TOKEN_USAGE_LOOKBACK = timedelta(days=2)
# The usage API caps each request to 366 days.
MAX_TOKEN_USAGE_WINDOW_DAYS = 366


@dlt.resource(primary_key="time_from", write_disposition="merge")
def agent_token_usage(time_from: datetime, time_to: datetime):
    """Daily input/output tokens spent by agent sessions, summed across the account."""
    # Buckets start at time_from, so start at midnight UTC to keep each day's key stable.
    day_start = time_from.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        response = requests.get(
            f"{AGENTS_API_URL}/usage",
            headers={"Authorization": f"Bearer {dlt.secrets['orchestra_api_token']}"},
            params={
                "time_from": day_start.isoformat(),
                "time_to": time_to.isoformat(),
                "bucket_size": 1440,
            },
        )
    except requests.HTTPError as e:
        if e.response.status_code != 403:
            raise
        print(
            "Skipping agent_token_usage: the API token needs permission to view account settings."
        )
        return
    yield [
        {
            "time_from": bucket["timeFrom"],
            "time_to": bucket["timeTo"],
            "total_input_tokens": bucket["values"]["totalInputTokens"],
            "total_output_tokens": bucket["values"]["totalOutputTokens"],
        }
        for bucket in response.json()["buckets"]
    ]


def _incident_events_since(incident_id: str, since: datetime | None):
    """Yield pages of an incident's events inserted at or after `since` (all if None)."""
    page = 1
    while True:
        response = requests.get(
            f"{ENGINE_API_URL}/incidents/{incident_id}/events",
            headers={"Authorization": f"Bearer {dlt.secrets['orchestra_api_token']}"},
            params={"page": page, "page_size": 100},
        )
        body = response.json()
        events = body["results"]
        yield [
            event
            for event in events
            if since is None or datetime.fromisoformat(event["insertedAt"]) >= since
        ]
        # Events come newest first, so stop at the first page reaching back past `since`.
        if (
            page * 100 >= body["total"]
            or not events
            or (since and datetime.fromisoformat(events[-1]["insertedAt"]) < since)
        ):
            return
        page += 1


@dlt.transformer(primary_key="incidentEventId", write_disposition="merge")
def incident_events(incidents: list[dict], since: datetime | None):
    """Events added since `since` to each incident and the incidents merged into it.
    A new event bumps its incident's updatedAt, so older incidents are skipped."""
    for parent in incidents:
        for incident in [parent, *parent.get("children", [])]:
            if since and datetime.fromisoformat(incident["updatedAt"]) < since:
                continue
            yield from _incident_events_since(incident["incidentId"], since)


def _time_filtered_resource(name: str, time_from: str, time_to: str) -> dict:
    return {
        "name": name,
        "endpoint": {
            "paginator": PageNumberPaginator(base_page=1),
            "params": {"time_from": time_from, "time_to": time_to},
        },
    }


def _orchestra_api_config(
    windows: dict[str, tuple[str, str]], include_snapshots: bool
) -> dict:
    resources = [
        _time_filtered_resource(name, *windows[name])
        for name in TIME_FILTERED_RESOURCES
    ]
    if include_snapshots:
        resources.append(
            {
                "name": "assets",
                "endpoint": {
                    "paginator": PageNumberPaginator(base_page=1),
                },
                "primary_key": "assetId",
            }
        )
        resources.append(
            {
                "name": "incidents",
                "endpoint": {
                    "paginator": PageNumberPaginator(base_page=1),
                    # A stable sort, so pages don't shift while they're read.
                    "params": {
                        "include_archived": True,
                        "sort_column": "created_at",
                        "sort_direction": "asc",
                    },
                },
                "primary_key": "incidentId",
            }
        )

    return {
        "client": {
            "base_url": f"{ENGINE_API_URL}/",
            "auth": {
                "type": "bearer",
                "token": dlt.secrets["orchestra_api_token"],
            },
        },
        "resource_defaults": {
            "write_disposition": "merge",
            "endpoint": {
                "params": {
                    "page_size": 100,
                },
            },
            "primary_key": "id",
        },
        "resources": resources,
    }


def build_backfill_source(time_from: str, time_to: str):
    windows = {name: (time_from, time_to) for name in TIME_FILTERED_RESOURCES}
    return rest_api_source(_orchestra_api_config(windows, include_snapshots=False))


# Named like rest_api_source so every load shares one dlt schema.
@dlt.source(name="rest_api")
def orchestra_metadata_since_last_run(backfilled_days: int = 0):
    """pipeline_runs/task_runs/operations changed since the previous successful run,
    plus a full snapshot of assets and incidents, and the incident events added since.

    The window's end is kept in dlt source state, which dlt stores in the destination,
    so it survives the fresh container each Orchestra task runs in. A failed load does
    not advance it, so the next run re-reads the same window.
    """
    state = dlt.current.source_state()
    time_to = datetime.now(timezone.utc)
    earliest_time_from = time_to - timedelta(days=MAX_BACKFILL_WINDOW_DAYS)

    # Events have no 7-day API limit: read all since the last run, or all on a first run.
    events_since = None
    if "time_to" in state:
        last_time_to = datetime.fromisoformat(state["time_to"])
        time_from = last_time_to - WINDOW_OVERLAP
        events_since = time_from
        if time_from < earliest_time_from:
            if last_time_to < min(
                earliest_time_from, time_to - timedelta(days=backfilled_days)
            ):
                print(
                    f"The last successful load ended at {state['time_to']}, more than "
                    f"{MAX_BACKFILL_WINDOW_DAYS} days ago. Loading the last "
                    f"{MAX_BACKFILL_WINDOW_DAYS} days only; run with --backfill-days to fill the gap."
                )
            time_from = earliest_time_from
    else:
        time_from = earliest_time_from

    print(
        f"Loading pipeline_runs/task_runs/operations: {time_from.isoformat()} -> {time_to.isoformat()}"
    )

    # dlt only commits state written while a resource is extracted, not in the source body.
    @dlt.resource
    def advance_load_window():
        dlt.current.source_state()["time_to"] = time_to.isoformat()
        yield from ()

    windows = {
        name: (time_from.isoformat(), time_to.isoformat())
        for name in TIME_FILTERED_RESOURCES
    }
    windows["operations"] = (
        max(time_from - OPERATIONS_LOOKBACK, earliest_time_from).isoformat(),
        time_to.isoformat(),
    )
    api_resources = rest_api_resources(
        _orchestra_api_config(windows, include_snapshots=True)
    )
    incidents = next(r for r in api_resources if r.name == "incidents")
    return [
        *api_resources,
        incidents | incident_events(events_since),
        agent_token_usage(time_from - TOKEN_USAGE_LOOKBACK, time_to),
        advance_load_window,
    ]


@dlt.source(name="rest_api")
def agent_token_usage_backfill(days: int):
    time_to = datetime.now(timezone.utc)
    days = min(days, MAX_TOKEN_USAGE_WINDOW_DAYS)
    return agent_token_usage(time_to - timedelta(days=days), time_to)


def _backfill_windows(days: int):
    """Yield (time_from, time_to) ISO 8601 windows covering the last `days` days,
    newest first, each spanning at most MAX_BACKFILL_WINDOW_DAYS (the API limit)."""
    window_end = datetime.now(timezone.utc)
    earliest_start = max(window_end - timedelta(days=days), EARLIEST_BACKFILL_DATE)

    while window_end > earliest_start:
        window_start = max(
            window_end - timedelta(days=MAX_BACKFILL_WINDOW_DAYS), earliest_start
        )
        yield window_start.isoformat(), window_end.isoformat()
        window_end = window_start


def _snowflake(c: LinkedConnection):
    return dlt.destinations.snowflake(
        credentials={
            "host": c["snowflake_account"],
            "username": c["snowflake_user"],
            "password": c.get("snowflake_password"),
            "private_key": c.get("snowflake_private_key"),
            "private_key_passphrase": c.get("snowflake_private_key_passphrase"),
            "role": c["snowflake_role"],
            "warehouse": c["snowflake_warehouse"],
            "database": c["snowflake_database"],
        }
    )


def _bigquery(c: LinkedConnection):
    info = c["service_account_json"]
    return dlt.destinations.bigquery(
        credentials=info if isinstance(info, str) else json.dumps(info),
        location=c["location"],
    )


def _mssql(c: LinkedConnection):
    if c["authentication_type"] != "USERNAME_PASSWORD":
        raise ValueError("Only username/password SQL Server connections are supported.")
    return dlt.destinations.mssql(
        credentials={
            "host": c["server"],
            "port": int(c["port"]),
            "database": c["database"],
            "username": c["user"],
            "password": c["password"],
        }
    )


def _motherduck(c: LinkedConnection):
    return dlt.destinations.motherduck(
        credentials={"database": c["database_name"], "password": c["access_token"]}
    )


# warehouse argument -> (Orchestra integration, builds a dlt destination from its fields)
LINKED_DESTINATIONS = {
    "snowflake": ("SNOWFLAKE", _snowflake),
    "bigquery": ("GCP_BIG_QUERY", _bigquery),
    "mssql": ("SQL_SERVER", _mssql),
    "motherduck": ("MOTHERDUCK", _motherduck),
}


def destination_for(warehouse: str, connection_id: str | None = None):
    """The warehouse connection linked to the Python connection, if there is one.
    Otherwise dlt reads DESTINATION__<WAREHOUSE>__CREDENTIALS__* from the secrets."""
    integration, build = LINKED_DESTINATIONS.get(warehouse, (None, None))
    if not any(c.integration == integration for c in list_linked_connections()):
        return warehouse
    connection = get_linked_connection(integration, connection_id)
    print(f"Using linked {integration} connection '{connection.connection_id}'.")
    return build(connection)


def orchestra_metadata_api_dlt_pipeline(
    warehouse: str,
    backfill_days: int = 0,
    dataset_name: str = "orchestra_metadata_app",
    connection_id: str | None = None,
) -> None:
    pipeline = dlt.pipeline(
        pipeline_name="orchestra_metadata",
        destination=destination_for(warehouse, connection_id),
        dataset_name=dataset_name,
    )

    if backfill_days > 0:
        for time_from, time_to in _backfill_windows(backfill_days):
            print(
                f"Backfilling pipeline_runs/task_runs/operations: {time_from} -> {time_to}"
            )
            load_info = pipeline.run(build_backfill_source(time_from, time_to))
            print(load_info)
        load_info = pipeline.run(agent_token_usage_backfill(backfill_days))
        print(load_info)

    # Each Orchestra task runs in a fresh container, so restore the previous run's
    # state from the destination before reading it.
    pipeline.sync_destination()
    load_info = pipeline.run(orchestra_metadata_since_last_run(backfill_days))
    print(load_info)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Load Orchestra metadata into a warehouse via dlt.",
    )
    parser.add_argument(
        "warehouse",
        help="Destination warehouse (e.g. snowflake, bigquery, mssql, motherduck).",
    )
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=0,
        help=(
            "Number of days of pipeline_runs/task_runs/operations history to backfill "
            f"before the standard load. Chunked automatically into {MAX_BACKFILL_WINDOW_DAYS}"
            "-day requests to respect the Orchestra API's time window limit. "
            "Defaults to 0 (no backfill)."
        ),
    )
    parser.add_argument(
        "--dataset-name",
        default="orchestra_metadata_app",
        help="Schema (dataset in BigQuery) to load into. Defaults to orchestra_metadata_app.",
    )
    parser.add_argument(
        "--connection-id",
        help="Linked warehouse connection to use, when several of that warehouse are linked.",
    )
    args = parser.parse_args()

    orchestra_metadata_api_dlt_pipeline(
        args.warehouse,
        backfill_days=args.backfill_days,
        dataset_name=args.dataset_name,
        connection_id=args.connection_id,
    )
