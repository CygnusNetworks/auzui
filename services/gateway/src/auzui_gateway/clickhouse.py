"""ClickHouse (Zabbix 8.0 history provider) query path.

Zabbix 8.0 can store history in ClickHouse: tables `history` (float) and
`history_uint` (uint) with columns `itemid UInt64, clock_ns DateTime64(9),
value`, primary key `(itemid, clock_ns)`. This client reads those tables
directly with the same server-side downsampling the Influx path does with
Flux `aggregateWindow`, so it is a drop-in replacement for InfluxClient.

Semantics deliberately mirror the Flux query in influx.py:
- one point per (itemid, window), windows aligned to the epoch;
- the timestamp is the window END (aggregateWindow's default timeSrc
  "_stop"), so charts look identical whichever backend serves them;
- empty windows are omitted (createEmpty: false).

Long ranges: Zabbix keeps no trends with the ClickHouse provider and the raw
tables expire with their TTL. If hourly rollup tables are configured
(clickhouse_trends_table/_uint_table), windows of an hour or more are served
from them instead (build_trends_sql), so charts reach past the raw retention.

All user-controlled values go in as typed query parameters ({name:Type}),
never by string interpolation.
"""

import asyncio
import logging

import httpx
from fastapi import HTTPException

from .config import Settings
from .influx import choose_every

logger = logging.getLogger(__name__)

# Aggregate expressions per auzui fn. `last` = value with the newest
# timestamp inside the window (Flux `last` on time-sorted data).
_AGGREGATES = {
    "last": "argMax(value, clock_ns)",
    "mean": "avg(value)",
    "min": "min(value)",
    "max": "max(value)",
}

TABLES = ("history", "history_uint")

# Same fns over hourly rollup rows (value_min/value_avg/value_max per hour).
# `mean` is the mean of the hourly averages (hours of one item hold roughly
# the same number of samples); `last` is the newest hour's average.
_TREND_AGGREGATES = {
    "last": "argMax(value_avg, clock)",
    "mean": "avg(value_avg)",
    "min": "min(value_min)",
    "max": "max(value_max)",
}

HOUR = 3600


def build_sql(database: str, fn: str) -> str:
    """Downsampling query over both numeric history tables.

    The request does not carry value types, so both tables are queried; the
    `itemid IN` filter hits the primary key, so the table that does not hold
    an item costs only an index lookup.
    """
    agg = _AGGREGATES[fn]
    union = "\n    UNION ALL\n".join(
        f"    SELECT itemid, clock_ns, toFloat64(value) AS value FROM {database}.{t}\n"
        "    WHERE itemid IN {itemids:Array(UInt64)}\n"
        "      AND clock_ns >= toDateTime64({start:Int64}, 9)\n"
        "      AND clock_ns < toDateTime64({end:Int64}, 9)"
        for t in TABLES
    )
    return (
        "SELECT toString(itemid) AS itemid,\n"
        "       toUnixTimestamp(toStartOfInterval(clock_ns, INTERVAL {every:UInt32} SECOND))"
        " + {every:UInt32} AS t,\n"
        f"       {agg} AS v\n"
        f"FROM (\n{union}\n)\n"
        "GROUP BY itemid, t\n"
        "ORDER BY itemid, t\n"
        "FORMAT JSONCompact"
    )


def build_trends_sql(database: str, fn: str, tables: tuple[str, str]) -> str:
    """Downsampling query over the hourly rollups (float, uint).

    Same output shape and window semantics as build_sql; `every` is a whole
    number of hours, so each hourly row falls into exactly one window. The
    rollups may be views that GROUP BY (itemid, clock); the itemid/clock
    filter is pushed down into them.
    """
    agg = _TREND_AGGREGATES[fn]
    union = "\n    UNION ALL\n".join(
        "    SELECT itemid, clock, toFloat64(value_min) AS value_min,"
        " toFloat64(value_avg) AS value_avg, toFloat64(value_max) AS value_max"
        f" FROM {database}.{t}\n"
        "    WHERE itemid IN {itemids:Array(UInt64)}\n"
        "      AND clock >= toDateTime({start:Int64})\n"
        "      AND clock < toDateTime({end:Int64})"
        for t in tables
    )
    return (
        "SELECT toString(itemid) AS itemid,\n"
        "       toUnixTimestamp(toStartOfInterval(clock, INTERVAL {every:UInt32} SECOND))"
        " + {every:UInt32} AS t,\n"
        f"       {agg} AS v\n"
        f"FROM (\n{union}\n)\n"
        "GROUP BY itemid, t\n"
        "ORDER BY itemid, t\n"
        "FORMAT JSONCompact"
    )


def trends_every(every: int, settings: Settings) -> int | None:
    """Window for the rollup path, or None to read raw history.

    Rollups are used once the window reaches clickhouse_trends_min_window_seconds
    and both tables are configured; the window is rounded up to whole hours.
    """
    threshold = settings.clickhouse_trends_min_window_seconds
    if not settings.clickhouse_trends_table or every < threshold:
        return None
    return -(-every // HOUR) * HOUR


class ClickHouseClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Pooled keep-alive connection: for small queries the TCP/HTTP setup
        # costs more than the query itself (ClickHouse answers in ~3 ms).
        self._http: httpx.AsyncClient | None = None
        # The SPA fires one query per chart at once; ClickHouse rejects the
        # excess (TOO_MANY_SIMULTANEOUS_QUERIES), so cap in-flight requests
        # and let the rest queue. Created lazily to bind to the running loop.
        self._sem: asyncio.Semaphore | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._settings.clickhouse_timeout)
        return self._http

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._settings.clickhouse_max_concurrent)
        return self._sem

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def query_series(
        self, itemids: list[str], start: int, end: int, points: int, fn: str
    ) -> dict[str, list[tuple[float, float]]]:
        s = self._settings
        every = choose_every(start, end, points, s.clickhouse_min_window_seconds)
        hourly = trends_every(every, s)
        if hourly is None:
            sql = build_sql(s.clickhouse_database, fn)
        else:
            every = hourly
            sql = build_trends_sql(
                s.clickhouse_database,
                fn,
                (s.clickhouse_trends_table, s.clickhouse_trends_uint_table),
            )
        params = {
            "param_itemids": "[" + ",".join(str(int(i)) for i in itemids) + "]",
            "param_start": str(start),
            "param_end": str(end),
            "param_every": str(every),
        }
        headers = {}
        if s.clickhouse_user:
            headers["X-ClickHouse-User"] = s.clickhouse_user
            headers["X-ClickHouse-Key"] = s.clickhouse_password
        try:
            async with self._semaphore():
                res = await self._client().post(
                    s.clickhouse_url.rstrip("/") + "/",
                    params=params,
                    headers=headers,
                    content=sql,
                )
        except httpx.TimeoutException as e:
            raise HTTPException(504, "ClickHouse timeout") from e
        except httpx.HTTPError as e:
            raise HTTPException(502, f"ClickHouse unreachable: {e.__class__.__name__}") from e

        if res.status_code != 200:
            logger.warning("clickhouse query failed: %s %s", res.status_code, res.text[:300])
            raise HTTPException(502, f"ClickHouse returned HTTP {res.status_code}")

        return _parse_json_compact(res.json(), itemids)


def _parse_json_compact(body: dict, itemids: list[str]) -> dict[str, list[tuple[float, float]]]:
    """Parse FORMAT JSONCompact rows [itemid, t, v] into {itemid: [(t, v)]}."""
    series: dict[str, list[tuple[float, float]]] = {i: [] for i in itemids}
    for row in body.get("data", []):
        itemid, t, v = str(row[0]), row[1], row[2]
        if itemid not in series or v is None:
            continue
        try:
            series[itemid].append((float(t), float(v)))
        except (TypeError, ValueError):
            continue
    return series
