"""Certificate selection: earliest-issued cover, tie-break, revoked diagnostics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core import (
    evaluate_condition,
    group_certificates_by_bench,
    load_certificates_for_benches,
    select_certificate,
    select_certificates_for_records,
)
from app.models import Certificate, DischargeRecord
from tests.helpers import cert, post_ok, record, ts

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _record(cycle: int, start_day: int, duration_hours: int = 3) -> dict:
    return record(
        cycle=cycle,
        start=ts(start_day),
        end=ts(start_day, hour=duration_hours),
    )


# ---------------------------------------------------------------------------
# HTTP-level selection behaviour
# ---------------------------------------------------------------------------


def test_earliest_issued_covering_certificate_is_cited(client, session_factory):
    # The API stamps issued_at, so filing order equals issue order over HTTP.
    # Seed explicit issue times to prove the cited certificate follows
    # issued_at, not the order in which a supplementary cover was filed.
    post_ok(client, "/records", _record(1, 2))
    session = session_factory()
    session.add(
        Certificate(
            certificate_no="C-LATE",
            bench_id="BENCH-1",
            valid_from=BASE,
            valid_to=BASE + timedelta(days=40),
            issued_at=BASE + timedelta(days=2),
        )
    )
    session.add(
        Certificate(
            certificate_no="C-EARLY",
            bench_id="BENCH-1",
            valid_from=BASE,
            valid_to=BASE + timedelta(days=40),
            issued_at=BASE + timedelta(days=1),
        )
    )
    session.commit()
    session.close()
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert [p["certificate_no"] for p in cell["points"]] == ["C-EARLY"]


def test_same_instant_issue_tie_breaks_on_certificate_id(client, session_factory):
    # Two certificates with an identical issued_at are ordered by row id.
    post_ok(client, "/records", _record(1, 2))
    session = session_factory()
    for number in ("C-B", "C-A"):
        session.add(
            Certificate(
                certificate_no=number,
                bench_id="BENCH-1",
                valid_from=BASE,
                valid_to=BASE + timedelta(days=40),
                issued_at=BASE + timedelta(days=1),
            )
        )
    session.commit()
    session.close()
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    # C-B was inserted first, so it has the lower id and is cited.
    assert [p["certificate_no"] for p in cell["points"]] == ["C-B"]


def test_endpoints_may_coincide_with_certificate_window(client):
    # Discharge exactly [valid_from, valid_to] is fully covered.
    post_ok(client, "/certificates", cert("C1", valid_from=ts(1), valid_to=ts(1, hour=3)))
    post_ok(client, "/records", _record(1, 1))
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [1]


def test_revoked_diagnostic_lists_every_covering_revoked_certificate(client):
    post_ok(client, "/certificates", cert("C-R1", valid_from=ts(0), valid_to=ts(10)))
    post_ok(client, "/certificates", cert("C-R2", valid_from=ts(0), valid_to=ts(20)))
    post_ok(client, "/certificates", cert("C-R3", valid_from=ts(0), valid_to=ts(1)))
    post_ok(client, "/records", _record(1, 2))
    for number in ("C-R1", "C-R2", "C-R3"):
        post_ok(
            client, f"/certificates/{number}/revoke", {"reason": "x"}, expected=200
        )
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    excluded = cell["excluded_cycles"][0]
    assert excluded["reason"] == "certificate_revoked"
    # Only revoked certificates that actually cover the discharge are named;
    # C-R3 expires before the discharge ends.
    assert "C-R1" in excluded["detail"] and "C-R2" in excluded["detail"]
    assert "C-R3" not in excluded["detail"]


# ---------------------------------------------------------------------------
# Direct model-level checks
# ---------------------------------------------------------------------------


def _cert(number, vf, vt, issued=None, revoked=False, bench="BENCH-1"):
    value = Certificate(
        certificate_no=number,
        bench_id=bench,
        valid_from=vf,
        valid_to=vt,
        issued_at=issued or BASE,
    )
    if revoked:
        value.revoked_at = BASE + timedelta(days=100)
        value.revocation_reason = "test"
    return value


def _discharge(cycle, start, end):
    return DischargeRecord(
        cell_id="CELL-A",
        cycle_index=cycle,
        revision=1,
        bench_id="BENCH-1",
        started_at=start,
        ended_at=end,
        temperature_c=25,
        c_rate=1,
        capacity_ah=100,
    )


def test_batch_selection_matches_reference_on_overlapping_windows(session):
    # The sweep is validated against the linear reference on this fixed set and
    # on randomized sets below.
    # Deterministic tricky set: certificates with staggered issue times and
    # gaps, plus one revoked certificate covering a discharge with no active
    # cover.
    certs = [
        _cert("A", BASE, BASE + timedelta(hours=10), BASE + timedelta(hours=2)),
        _cert("B", BASE, BASE + timedelta(hours=30), BASE + timedelta(hours=1)),
        _cert("C", BASE + timedelta(hours=5), BASE + timedelta(hours=40), BASE + timedelta(hours=3)),
        _cert("R", BASE, BASE + timedelta(hours=50), BASE, revoked=True),
        _cert("D", BASE + timedelta(hours=60), BASE + timedelta(hours=80), BASE + timedelta(hours=9)),
    ]
    for value in certs:
        session.add(value)
    records = [
        _discharge(1, BASE + timedelta(hours=4), BASE + timedelta(hours=8)),
        _discharge(2, BASE + timedelta(hours=1), BASE + timedelta(hours=9)),
        _discharge(3, BASE + timedelta(hours=61), BASE + timedelta(hours=70)),
        _discharge(4, BASE + timedelta(hours=45), BASE + timedelta(hours=55)),
    ]
    for value in records:
        session.add(value)
    session.flush()

    grouped = group_certificates_by_bench(certs)
    selections = select_certificates_for_records(records, grouped)
    for value in records:
        expected = select_certificate(value, certs)
        actual = selections[value.id]
        assert actual.reason == expected.reason
        assert actual.detail == expected.detail
        assert (actual.certificate.id if actual.certificate else None) == (
            expected.certificate.id if expected.certificate else None
        )


def test_batch_selection_matches_reference_on_randomized_windows(session):
    import random

    rng = random.Random(1234)
    for trial in range(200):
        session.query(Certificate).delete()
        session.query(DischargeRecord).delete()
        session.flush()
        certs = []
        for index in range(rng.randint(0, 8)):
            start = BASE + timedelta(hours=rng.randint(0, 40))
            certs.append(
                _cert(
                    f"C{index}",
                    start,
                    start + timedelta(hours=rng.randint(1, 40)),
                    BASE + timedelta(hours=rng.randint(0, 50)),
                    revoked=rng.random() < 0.35,
                )
            )
        records = []
        for index in range(rng.randint(0, 10)):
            start = BASE + timedelta(hours=rng.randint(0, 50))
            records.append(
                _discharge(index + 1, start, start + timedelta(hours=rng.randint(1, 8)))
            )
        session.add_all(certs + records)
        session.flush()
        selections = select_certificates_for_records(
            records, group_certificates_by_bench(certs)
        )
        for value in records:
            expected = select_certificate(value, certs)
            actual = selections[value.id]
            assert actual.reason == expected.reason, trial
            assert actual.detail == expected.detail, trial
            assert (actual.certificate.id if actual.certificate else None) == (
                expected.certificate.id if expected.certificate else None
            ), trial


def test_batch_selection_only_reads_benches_in_batch(session):
    session.add_all(
        [
            _cert("WANTED", BASE, BASE + timedelta(days=30), bench="BENCH-1"),
            _cert("OTHER", BASE, BASE + timedelta(days=30), bench="BENCH-2"),
        ]
    )
    session.flush()
    loaded = load_certificates_for_benches(session, {"BENCH-1"})
    assert [value.certificate_no for value in loaded] == ["WANTED"]


def test_evaluation_ignores_other_benches_certificates(session):
    # A certificate on an unrelated bench is never consulted for BENCH-1.
    session.add_all(
        [
            _cert("B1", BASE, BASE + timedelta(days=30), bench="BENCH-1"),
            _cert("B2", BASE, BASE + timedelta(days=30), bench="BENCH-2"),
            _discharge(1, BASE + timedelta(hours=1), BASE + timedelta(hours=2)),
        ]
    )
    session.flush()
    evaluations = evaluate_condition(session, Decimal(25), Decimal(1))
    cell = evaluations["CELL-A"]
    assert [q.certificate.certificate_no for q in cell.qualifying] == ["B1"]


def test_revoked_reporting_skips_non_covering_certificates(session):
    # Many revoked certificates expire before the discharge; the diagnostic
    # must name only the covering ones.
    records = [_discharge(1, BASE + timedelta(days=10), BASE + timedelta(days=11))]
    certs = [
        _cert(f"R{i}", BASE + timedelta(days=i), BASE + timedelta(days=i + 1), revoked=True)
        for i in range(20)
    ]
    for value in records + certs:
        session.add(value)
    session.flush()
    selections = select_certificates_for_records(records, group_certificates_by_bench(certs))
    selection = selections[records[0].id]
    assert selection.reason == "certificate_revoked"
    assert "R10" in selection.detail
    assert "R0" not in selection.detail


def test_snapshot_pins_one_committed_state(session_factory):
    """A writer committing after a preview starts is invisible to that preview.

    WAL mode (as in production) lets the writer commit while the reader holds
    its snapshot; the reader must keep seeing the state from preview start and
    a later transaction must see both certificates.
    """
    from app.db import read_snapshot

    writer = session_factory()
    writer.add(_cert("BASE", BASE, BASE + timedelta(days=30)))
    writer.add(_discharge(1, BASE + timedelta(hours=1), BASE + timedelta(hours=2)))
    writer.commit()
    writer.close()

    session = session_factory()
    with read_snapshot(session):
        assert {value.certificate_no for value in session.scalars(select(Certificate))} == {
            "BASE"
        }
        other = session_factory()
        other.add(_cert("LATE", BASE, BASE + timedelta(days=30)))
        other.commit()  # must not block or leak into the open snapshot
        other.close()
        assert {value.certificate_no for value in session.scalars(select(Certificate))} == {
            "BASE"
        }
    # The next transaction sees the new certificate.
    later = session_factory()
    assert {value.certificate_no for value in later.scalars(select(Certificate))} == {
        "BASE",
        "LATE",
    }
    later.close()
    session.close()
