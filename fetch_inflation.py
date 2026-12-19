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
EUROSTAT_FX_URL = (
    "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/ert_bil_eur_m"
)
DEFAULT_GEO = "HU"
DEFAULT_COICOP = "TOTAL"
DEFAULT_UNIT = "I25"
DEFAULT_SYMBOL = "CPI"
DEFAULT_QUOTE_CURRENCY = "HUF"
DEFAULT_FX_STATINFO = "AVG"
DEFAULT_TARGET_CURRENCIES = ("EUR", "USD")
DEFAULT_SINCE = "2023-01"
DEFAULT_TIMEOUT = 30
CONVERTED_PRECISION = 6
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


def build_eurostat_fx_url(
    currencies: list[str] | tuple[str, ...],
    statinfo: str = DEFAULT_FX_STATINFO,
    since: str | None = DEFAULT_SINCE,
) -> str:
    """Build the Eurostat Statistics API URL for monthly EUR exchange rates."""
    unique_currencies: list[str] = []
    for currency in currencies:
        code = currency.upper()
        if code != "EUR" and code not in unique_currencies:
            unique_currencies.append(code)

    if not unique_currencies:
        raise ValueError("At least one non-EUR currency is required for FX lookup")

    params: dict[str, str | list[str]] = {
        "format": "JSON",
        "lang": "EN",
        "statinfo": statinfo,
        "currency": unique_currencies,
    }
    if since:
        params["sinceTimePeriod"] = since
    return f"{EUROSTAT_FX_URL}?{urlencode(params, doseq=True)}"


def _category_positions(raw_index: Any, dim_name: str) -> list[tuple[str, int]]:
    if isinstance(raw_index, dict):
        return list(raw_index.items())
    if isinstance(raw_index, list):
        return [(str(label), pos) for pos, label in enumerate(raw_index)]
    raise ValueError(f"Unsupported JSON-stat '{dim_name}' category index format")


def _lookup_jsonstat_value(values: Any, pos: int) -> Any:
    if isinstance(values, dict):
        raw_value = values.get(str(pos))
        if raw_value is None:
            raw_value = values.get(pos)
        return raw_value
    if isinstance(values, list):
        return values[pos] if 0 <= pos < len(values) else None
    raise ValueError("Unsupported JSON-stat 'value' container type")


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

    period_positions = _category_positions(
        payload["dimension"]["time"]["category"]["index"],
        "time",
    )
    values = payload["value"]
    observations: list[InflationObservation] = []
    for period, pos in period_positions:
        if not PERIOD_RE.match(period):
            raise ValueError(f"Malformed period string: {period!r}")

        raw_value = _lookup_jsonstat_value(values, pos)
        if raw_value is None:
            continue

        observations.append(InflationObservation(period=period, value=float(raw_value)))

    observations.sort(key=lambda obs: obs.period)
    return observations


def parse_eurostat_fx_jsonstat(
    payload: dict[str, Any],
) -> dict[str, dict[str, float]]:
    """Parse Eurostat monthly EUR FX JSON-stat payload into {currency: {period: rate}}."""
    for required_key in ("id", "size", "dimension", "value"):
        if required_key not in payload:
            raise ValueError(f"Missing required JSON-stat field: {required_key}")

    dim_ids = payload["id"]
    dim_sizes = payload["size"]
    if "currency" not in dim_ids or "time" not in dim_ids:
        raise ValueError("JSON-stat payload must contain 'currency' and 'time' dimensions")
    if len(dim_ids) != len(dim_sizes):
        raise ValueError("JSON-stat 'id' and 'size' lengths do not match")

    for dim_id, dim_size in zip(dim_ids, dim_sizes):
        if dim_id not in ("currency", "time") and dim_size != 1:
            raise ValueError(
                f"Expected dimension '{dim_id}' to have size 1, got {dim_size}"
            )

    strides: dict[str, int] = {}
    stride = 1
    for dim_id, dim_size in zip(reversed(dim_ids), reversed(dim_sizes)):
        strides[dim_id] = stride
        stride *= dim_size

    currency_positions = _category_positions(
        payload["dimension"]["currency"]["category"]["index"],
        "currency",
    )
    time_positions = _category_positions(
        payload["dimension"]["time"]["category"]["index"],
        "time",
    )
    currency_stride = strides["currency"]
    time_stride = strides["time"]
    values = payload["value"]

    rates: dict[str, dict[str, float]] = {}
    for currency, c_pos in currency_positions:
        currency_rates: dict[str, float] = {}
        for period, t_pos in time_positions:
            if not PERIOD_RE.match(period):
                raise ValueError(f"Malformed period string: {period!r}")

            flat_index = c_pos * currency_stride + t_pos * time_stride
            raw_value = _lookup_jsonstat_value(values, flat_index)
            if raw_value is None:
                continue

            currency_rates[period] = float(raw_value)

        rates[currency.upper()] = dict(sorted(currency_rates.items()))

    return rates


def _fetch_json(url: str, timeout: int) -> dict[str, Any]:
    request = Request(
        url,
        headers={
            "User-Agent": "bc-prices/0.1",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_eurostat_hicp(
    geo: str = DEFAULT_GEO,
    unit: str = DEFAULT_UNIT,
    coicop: str = DEFAULT_COICOP,
    since: str | None = DEFAULT_SINCE,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[InflationObservation]:
    """Fetch and parse monthly HICP observations from the Eurostat Statistics API."""
    url = build_eurostat_url(geo=geo, unit=unit, coicop=coicop, since=since)
    return parse_eurostat_jsonstat(_fetch_json(url, timeout=timeout))


def fetch_eurostat_fx_rates(
    currencies: list[str] | tuple[str, ...],
    statinfo: str = DEFAULT_FX_STATINFO,
    since: str | None = DEFAULT_SINCE,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, dict[str, float]]:
    """Fetch monthly EUR exchange rates from the Eurostat Statistics API."""
    non_eur = [c.upper() for c in currencies if c.upper() != "EUR"]
    if not non_eur:
        return {}
    url = build_eurostat_fx_url(non_eur, statinfo=statinfo, since=since)
    return parse_eurostat_fx_jsonstat(_fetch_json(url, timeout=timeout))


def convert_inflation_observations(
    observations: list[InflationObservation],
    quote_currency: str,
    target_currencies: list[str] | tuple[str, ...],
    fx_rates: dict[str, dict[str, float]],
) -> dict[str, dict[str, float]]:
    """Convert monthly inflation index observations using EUR-based monthly FX rates."""
    base_code = quote_currency.upper()
    converted: dict[str, dict[str, float]] = {}

    for obs in observations:
        quote_per_eur = (
            1.0 if base_code == "EUR" else fx_rates.get(base_code, {}).get(obs.period)
        )
        if quote_per_eur is None or quote_per_eur == 0:
            continue

        period_converted: dict[str, float] = {}
        for target in target_currencies:
            target_code = target.upper()
            if target_code == base_code:
                continue

            target_per_eur = (
                1.0
                if target_code == "EUR"
                else fx_rates.get(target_code, {}).get(obs.period)
            )
            if target_per_eur is None:
                continue

            period_converted[target_code] = obs.value * (target_per_eur / quote_per_eur)

        if period_converted:
            converted[obs.period] = period_converted

    return converted


def _normalize_target_currencies(
    quote_currency: str,
    target_currencies: list[str] | tuple[str, ...] | None,
) -> list[str]:
    base_code = quote_currency.upper()
    raw_targets = (
        list(DEFAULT_TARGET_CURRENCIES)
        if target_currencies is None
        else list(target_currencies)
    )
    effective: list[str] = []
    for currency in raw_targets:
        code = currency.upper()
        if code != base_code and code not in effective:
            effective.append(code)
    return effective


def format_inflation_lines(
    observations: list[InflationObservation],
    symbol: str = DEFAULT_SYMBOL,
    quote_currency: str = DEFAULT_QUOTE_CURRENCY,
    converted_by_period: dict[str, dict[str, float]] | None = None,
    target_currencies: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Format inflation observations as aligned Beancount price directives."""
    base_code = quote_currency.upper()
    lines: list[str] = []
    for obs in observations:
        lines.append(
            store_prices.format_price_line(
                obs.price_date,
                symbol,
                obs.value,
                base_code,
                precision=2,
            )
        )
        period_converted = (converted_by_period or {}).get(obs.period, {})
        for target in target_currencies:
            target_code = target.upper()
            if target_code in period_converted:
                lines.append(
                    store_prices.format_price_line(
                        obs.price_date,
                        symbol,
                        period_converted[target_code],
                        target_code,
                        precision=CONVERTED_PRECISION,
                    )
                )
    return lines


def store_inflation_observations(
    output_dir: Path,
    observations: list[InflationObservation],
    symbol: str = DEFAULT_SYMBOL,
    quote_currency: str = DEFAULT_QUOTE_CURRENCY,
    converted_by_period: dict[str, dict[str, float]] | None = None,
    target_currencies: list[str] | tuple[str, ...] = (),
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
            converted_by_period=converted_by_period,
            target_currencies=target_currencies,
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
    target_currencies: list[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
) -> int:
    """Fetch Eurostat HICP observations, convert FX if requested, print, and store."""
    observations = fetch_eurostat_hicp(
        geo=geo,
        unit=unit,
        coicop=coicop,
        since=since,
    )
    effective_targets = _normalize_target_currencies(quote_currency, target_currencies)
    converted_by_period: dict[str, dict[str, float]] = {}
    if effective_targets:
        fx_rates = fetch_eurostat_fx_rates(
            [quote_currency, *effective_targets],
            since=since,
        )
        converted_by_period = convert_inflation_observations(
            observations,
            quote_currency=quote_currency,
            target_currencies=effective_targets,
            fx_rates=fx_rates,
        )

    lines = format_inflation_lines(
        observations,
        symbol=symbol,
        quote_currency=quote_currency,
        converted_by_period=converted_by_period,
        target_currencies=effective_targets,
    )
    for line in lines:
        print(line)

    if not dry_run:
        store_inflation_observations(
            output_dir,
            observations,
            symbol=symbol,
            quote_currency=quote_currency,
            converted_by_period=converted_by_period,
            target_currencies=effective_targets,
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
        "--target-currency",
        action="append",
        dest="target_currencies",
        default=None,
        help="Target currency to convert CPI into; repeat to specify multiple (default: EUR, USD)",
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
        target_currencies=args.target_currencies,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
