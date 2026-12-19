from argparse import ArgumentParser
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import store_prices


EUROSTAT_HICP_URL = (
    "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr"
)
DEFAULT_GEO = "HU"
DEFAULT_COICOP = "TOTAL"
DEFAULT_UNIT = "I25"
DEFAULT_SYMBOL = "CPI"
DEFAULT_QUOTE_CURRENCY = "HUF"
DEFAULT_SINCE = "2023-01"
DEFAULT_TIMEOUT = 30
PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")


@dataclass(frozen=True)
class InflationObservation:
    """Single monthly inflation index observation from Eurostat."""

    period: str
    value: float

    @property
    def year(self) -> str:
        return self.period[:4]

    @property
    def price_date(self) -> str:
        return f"{self.period}-01"


def build_eurostat_url(
    geo: str = DEFAULT_GEO,
    unit: str = DEFAULT_UNIT,
    coicop: str = DEFAULT_COICOP,
    since: str | None = DEFAULT_SINCE,
) -> str:
    """Build the Eurostat Statistics API URL for HICP JSON-stat data."""
    params: dict[str, str] = {
        "format": "JSON",
        "lang": "EN",
        "geo": geo,
        "coicop18": coicop,
        "unit": unit,
    }
    if since:
        params["sinceTimePeriod"] = since
    return f"{EUROSTAT_HICP_URL}?{urlencode(params)}"


def parse_eurostat_jsonstat(payload: dict[str, Any]) -> list[InflationObservation]:
    """Parse a single-series Eurostat JSON-stat payload into monthly observations."""
    for required_key in ("id", "size", "dimension", "value"):
        if required_key not in payload:
            raise ValueError(f"Missing required JSON-stat field: {required_key}")

    dim_ids = payload["id"]
    dim_sizes = payload["size"]
    if "time" not in dim_ids:
        raise ValueError("JSON-stat payload does not contain a 'time' dimension")
    if len(dim_ids) != len(dim_sizes):
        raise ValueError("JSON-stat 'id' and 'size' lengths do not match")

    for dim_id, dim_size in zip(dim_ids, dim_sizes):
        if dim_id != "time" and dim_size != 1:
            raise ValueError(
                f"Expected non-time dimension '{dim_id}' to have size 1, got {dim_size}"
            )

    raw_index = payload["dimension"]["time"]["category"]["index"]
    if isinstance(raw_index, dict):
        period_positions = raw_index.items()
    elif isinstance(raw_index, list):
        period_positions = ((period, pos) for pos, period in enumerate(raw_index))
    else:
        raise ValueError("Unsupported JSON-stat time category index format")

    values = payload["value"]
    observations: list[InflationObservation] = []
    for period, pos in period_positions:
        if not PERIOD_RE.match(period):
            raise ValueError(f"Malformed period string: {period!r}")

        if isinstance(values, dict):
            raw_value = values.get(str(pos))
            if raw_value is None:
                raw_value = values.get(pos)
        elif isinstance(values, list):
            raw_value = values[pos] if 0 <= pos < len(values) else None
        else:
            raise ValueError("Unsupported JSON-stat 'value' container type")

        if raw_value is None:
            continue

        observations.append(InflationObservation(period=period, value=float(raw_value)))

    observations.sort(key=lambda obs: obs.period)
    return observations


def fetch_eurostat_hicp(
    geo: str = DEFAULT_GEO,
    unit: str = DEFAULT_UNIT,
    coicop: str = DEFAULT_COICOP,
    since: str | None = DEFAULT_SINCE,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[InflationObservation]:
    """Fetch and parse monthly HICP observations from the Eurostat Statistics API."""
    url = build_eurostat_url(geo=geo, unit=unit, coicop=coicop, since=since)
    request = Request(
        url,
        headers={
            "User-Agent": "bc-prices/0.1",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return parse_eurostat_jsonstat(payload)


def format_inflation_lines(
    observations: list[InflationObservation],
    symbol: str = DEFAULT_SYMBOL,
    quote_currency: str = DEFAULT_QUOTE_CURRENCY,
) -> list[str]:
    """Format inflation observations as aligned Beancount price directives."""
    return [
        store_prices.format_price_line(
            obs.price_date,
            symbol,
            obs.value,
            quote_currency,
            precision=2,
        )
        for obs in observations
    ]


def store_inflation_observations(
    output_dir: Path,
    observations: list[InflationObservation],
    symbol: str = DEFAULT_SYMBOL,
    quote_currency: str = DEFAULT_QUOTE_CURRENCY,
) -> int:
    """Store inflation observations grouped by year into yearly Beancount files."""
    by_year: dict[str, list[InflationObservation]] = {}
    for obs in sorted(observations, key=lambda item: item.period):
        by_year.setdefault(obs.year, []).append(obs)

    for year in sorted(by_year):
        lines = format_inflation_lines(
            by_year[year],
            symbol=symbol,
            quote_currency=quote_currency,
        )
        store_prices.store_price_lines(output_dir, symbol, lines)

    return len(observations)


def fetch_and_store_inflation(
    output_dir: Path,
    geo: str = DEFAULT_GEO,
    unit: str = DEFAULT_UNIT,
    coicop: str = DEFAULT_COICOP,
    since: str | None = DEFAULT_SINCE,
    symbol: str = DEFAULT_SYMBOL,
    quote_currency: str = DEFAULT_QUOTE_CURRENCY,
    dry_run: bool = False,
) -> int:
    """Fetch Eurostat HICP observations, print directives, and optionally store them."""
    observations = fetch_eurostat_hicp(
        geo=geo,
        unit=unit,
        coicop=coicop,
        since=since,
    )
    lines = format_inflation_lines(
        observations,
        symbol=symbol,
        quote_currency=quote_currency,
    )
    for line in lines:
        print(line)

    if not dry_run:
        store_inflation_observations(
            output_dir,
            observations,
            symbol=symbol,
            quote_currency=quote_currency,
        )

    return len(observations)


def main() -> None:
    parser = ArgumentParser(
        description="Fetch monthly Eurostat HICP inflation index and store Beancount CPI prices."
    )
    parser.add_argument(
        "--output-dir",
        default=Path("prices"),
        type=Path,
        help="Directory where <year>/cpi.beancount files are stored",
    )
    parser.add_argument(
        "--since",
        default=DEFAULT_SINCE,
        help="First YYYY-MM period to fetch (default: 2023-01)",
    )
    parser.add_argument(
        "--geo",
        default=DEFAULT_GEO,
        help="Eurostat geo code (default: HU)",
    )
    parser.add_argument(
        "--unit",
        default=DEFAULT_UNIT,
        help="Eurostat HICP unit code (default: I25)",
    )
    parser.add_argument(
        "--coicop",
        default=DEFAULT_COICOP,
        help="Eurostat COICOP18 code (default: TOTAL)",
    )
    parser.add_argument(
        "--symbol",
        default=DEFAULT_SYMBOL,
        help="Beancount price symbol (default: CPI)",
    )
    parser.add_argument(
        "--currency",
        default=DEFAULT_QUOTE_CURRENCY,
        help="Quote currency for CPI price directives (default: HUF)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and print price directives without writing files",
    )
    args = parser.parse_args()

    fetch_and_store_inflation(
        args.output_dir,
        geo=args.geo,
        unit=args.unit,
        coicop=args.coicop,
        since=args.since,
        symbol=args.symbol,
        quote_currency=args.currency,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
