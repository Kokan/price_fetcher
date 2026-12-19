from urllib.parse import parse_qs, urlparse

import pytest

import fetch_inflation
import validate_prices


def test_build_eurostat_url_defaults_and_without_since():
    default_url = fetch_inflation.build_eurostat_url()
    parsed = urlparse(default_url)
    params = parse_qs(parsed.query)

    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == fetch_inflation.EUROSTAT_HICP_URL
    assert params == {
        "format": ["JSON"],
        "lang": ["EN"],
        "geo": ["HU"],
        "coicop18": ["TOTAL"],
        "unit": ["I25"],
        "sinceTimePeriod": ["2023-01"],
    }

    no_since_url = fetch_inflation.build_eurostat_url(since=None)
    no_since_params = parse_qs(urlparse(no_since_url).query)
    assert "sinceTimePeriod" not in no_since_params


def test_parse_eurostat_jsonstat_sparse_dict_sorted_and_skips_none():
    payload = {
        "id": ["freq", "unit", "coicop18", "geo", "time"],
        "size": [1, 1, 1, 1, 4],
        "dimension": {
            "time": {
                "category": {
                    "index": {
                        "2024-02": 2,
                        "2023-12": 0,
                        "2024-03": 3,
                        "2024-01": 1,
                    }
                }
            }
        },
        "value": {
            "0": 95.10,
            "1": None,
            "2": 96.45,
        },
    }

    observations = fetch_inflation.parse_eurostat_jsonstat(payload)

    assert observations == [
        fetch_inflation.InflationObservation(period="2023-12", value=95.10),
        fetch_inflation.InflationObservation(period="2024-02", value=96.45),
    ]
    assert observations[0].year == "2023"
    assert observations[0].price_date == "2023-12-01"


def test_parse_eurostat_jsonstat_dense_list_and_list_index():
    payload = {
        "id": ["freq", "unit", "coicop18", "geo", "time"],
        "size": [1, 1, 1, 1, 3],
        "dimension": {
            "time": {
                "category": {
                    "index": ["2025-02", "2025-01", "2025-03"],
                }
            }
        },
        "value": [100.2, 99.5, None],
    }

    observations = fetch_inflation.parse_eurostat_jsonstat(payload)

    assert observations == [
        fetch_inflation.InflationObservation(period="2025-01", value=99.5),
        fetch_inflation.InflationObservation(period="2025-02", value=100.2),
    ]


def test_parse_eurostat_jsonstat_rejects_multi_item_non_time_dimension():
    payload = {
        "id": ["freq", "unit", "coicop18", "geo", "time"],
        "size": [1, 2, 1, 1, 1],
        "dimension": {
            "time": {
                "category": {
                    "index": {"2025-01": 0},
                }
            }
        },
        "value": {"0": 100.0},
    }

    with pytest.raises(ValueError, match="unit"):
        fetch_inflation.parse_eurostat_jsonstat(payload)


def test_store_inflation_observations_multi_year_idempotent_and_valid(tmp_path):
    observations = [
        fetch_inflation.InflationObservation(period="2023-12", value=94.12),
        fetch_inflation.InflationObservation(period="2024-01", value=94.80),
        fetch_inflation.InflationObservation(period="2025-06", value=100.15),
        fetch_inflation.InflationObservation(period="2026-11", value=103.01),
    ]

    stored = fetch_inflation.store_inflation_observations(tmp_path, observations)
    assert stored == 4

    assert (tmp_path / "2023" / "cpi.beancount").read_text() == (
        "2023-12-01 price CPI                       94.12 HUF\n"
    )
    assert (tmp_path / "2024" / "cpi.beancount").read_text() == (
        "2024-01-01 price CPI                       94.80 HUF\n"
    )
    assert (tmp_path / "2025" / "cpi.beancount").read_text() == (
        "2025-06-01 price CPI                      100.15 HUF\n"
    )
    assert (tmp_path / "2026" / "cpi.beancount").read_text() == (
        "2026-11-01 price CPI                      103.01 HUF\n"
    )
    assert (tmp_path / "2026" / "main.beancount").read_text() == 'include "cpi.beancount"\n'
    assert (tmp_path / "main.beancount").read_text().splitlines() == [
        'include "2023/main.beancount"',
        'include "2024/main.beancount"',
        'include "2025/main.beancount"',
        'include "2026/main.beancount"',
    ]

    # Re-running with identical data is idempotent
    before = (tmp_path / "2026" / "cpi.beancount").read_text()
    fetch_inflation.store_inflation_observations(tmp_path, observations)
    assert (tmp_path / "2026" / "cpi.beancount").read_text() == before

    # Re-running with a revised value replaces the directive for that date
    revised = [
        fetch_inflation.InflationObservation(period="2026-11", value=103.25),
    ]
    fetch_inflation.store_inflation_observations(tmp_path, revised)
    assert (tmp_path / "2026" / "cpi.beancount").read_text() == (
        "2026-11-01 price CPI                      103.25 HUF\n"
    )

    assert validate_prices.validate_prices(tmp_path) == 0


def test_fetch_and_store_inflation_write_and_dry_run(monkeypatch, tmp_path, capsys):
    sample = [
        fetch_inflation.InflationObservation(period="2026-10", value=102.78),
        fetch_inflation.InflationObservation(period="2026-11", value=103.01),
    ]
    monkeypatch.setattr(fetch_inflation, "fetch_eurostat_hicp", lambda **_: sample)

    dry_dir = tmp_path / "dry"
    count_dry = fetch_inflation.fetch_and_store_inflation(dry_dir, dry_run=True)
    captured = capsys.readouterr().out.splitlines()

    assert count_dry == 2
    assert captured == [
        "2026-10-01 price CPI                      102.78 HUF",
        "2026-11-01 price CPI                      103.01 HUF",
    ]
    assert not dry_dir.exists()

    write_dir = tmp_path / "write"
    count_write = fetch_inflation.fetch_and_store_inflation(write_dir, dry_run=False)
    assert count_write == 2
    assert (write_dir / "2026" / "cpi.beancount").read_text().splitlines() == captured
