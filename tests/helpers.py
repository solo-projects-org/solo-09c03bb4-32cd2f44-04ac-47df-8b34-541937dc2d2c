"""Helpers for building test payloads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def ts(day: int, hour: int = 0, minute: int = 0) -> str:
    return (
        (BASE + timedelta(days=day, hours=hour, minutes=minute))
        .isoformat()
        .replace("+00:00", "Z")
    )


def record(
    cell: str = "CELL-A",
    cycle: int = 1,
    bench: str = "BENCH-1",
    start: str | None = None,
    end: str | None = None,
    temp: str = "25.0",
    crate: str = "1.0",
    capacity: str = "100.0",
) -> dict:
    start = start or ts(cycle * 2)
    end = end or ts(cycle * 2, hour=3)
    return {
        "cell_id": cell,
        "cycle_index": cycle,
        "bench_id": bench,
        "started_at": start,
        "ended_at": end,
        "temperature_c": temp,
        "c_rate": crate,
        "capacity_ah": capacity,
    }


def cert(
    number: str = "CERT-1",
    bench: str = "BENCH-1",
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> dict:
    return {
        "certificate_no": number,
        "bench_id": bench,
        "valid_from": valid_from or ts(0),
        "valid_to": valid_to or ts(60),
    }


def post_ok(client, url: str, payload: dict, expected: int = 201):
    response = client.post(url, json=payload)
    assert response.status_code == expected, response.text
    return response.json()


def put_ok(client, url: str, payload: dict, expected: int = 200):
    response = client.put(url, json=payload)
    assert response.status_code == expected, response.text
    return response.json()


def make_curve(
    client,
    cell: str = "CELL-A",
    temp: str = "25.0",
    crate: str = "1.0",
    cap_cycle_1: str = "100.0",
    cap_cycle_2: str = "99.0",
    cap_cycle_3: str | None = None,
    bench: str = "BENCH-1",
    cert_no: str = "CERT-1",
):
    """Record cycles and certificate, return the previewed basis digest."""

    post_ok(client, "/certificates", cert(cert_no, bench))
    post_ok(
        client,
        "/records",
        record(cell, 1, bench, temp=temp, crate=crate, capacity=cap_cycle_1),
    )
    post_ok(
        client,
        "/records",
        record(cell, 2, bench, temp=temp, crate=crate, capacity=cap_cycle_2),
    )
    if cap_cycle_3 is not None:
        post_ok(
            client,
            "/records",
            record(cell, 3, bench, temp=temp, crate=crate, capacity=cap_cycle_3),
        )
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": temp, "c_rate": crate},
        expected=200,
    )
    cell_basis = next(c for c in preview["cells"] if c["cell_id"] == cell)
    return cell_basis["basis_digest"]
