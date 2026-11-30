"""End-to-end API tests for records, certificates, previews and signing."""

from __future__ import annotations

from .helpers import cert, make_curve, post_ok, put_ok, record, ts


def sign(client, cell: str, digest: str, temp: str = "25.0", crate: str = "1.0"):
    return client.post(
        "/curves/sign",
        json={
            "cell_id": cell,
            "temperature_c": temp,
            "c_rate": crate,
            "expected_basis_digest": digest,
        },
    )


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def test_record_create_and_history(client):
    created = post_ok(client, "/records", record(cycle=1, capacity="100.5"))
    assert created["revision"] == 1
    assert created["is_current"] is True
    assert created["capacity_ah"] == "100.500000"
    assert created["started_at"].endswith("Z")

    corrected = put_ok(
        client,
        "/records/CELL-A/cycles/1",
        record(cycle=1, capacity="101.25"),
    )
    assert corrected["revision"] == 2
    assert corrected["capacity_ah"] == "101.250000"
    assert corrected["record_id"] != created["record_id"]

    history = client.get("/records/CELL-A/cycles/1").json()
    assert [r["revision"] for r in history["revisions"]] == [1, 2]
    assert history["revisions"][0]["is_current"] is False
    assert (
        history["revisions"][0]["superseded_by"] == history["revisions"][1]["record_id"]
    )


def test_duplicate_cycle_create_is_conflict(client):
    post_ok(client, "/records", record(cycle=1))
    response = client.post("/records", json=record(cycle=1, capacity="50"))
    assert response.status_code == 409
    assert response.json()["code"] == "cycle_already_recorded"


def test_identical_correction_rejected(client):
    post_ok(client, "/records", record(cycle=1))
    response = client.put("/records/CELL-A/cycles/1", json=record(cycle=1))
    assert response.status_code == 409
    assert response.json()["code"] == "correction_identical"


def test_correction_path_body_must_match(client):
    post_ok(client, "/records", record(cycle=1))
    response = client.put(
        "/records/CELL-A/cycles/1", json=record(cycle=1, cell="CELL-B")
    )
    assert response.status_code == 409
    assert response.json()["code"] == "identifier_mismatch"


def test_path_id_with_slash_is_not_routable(client):
    # Cell ids with '/' cannot be addressed by the correction route, so they
    # are rejected at creation instead of being silently unroutable later.
    response = client.post("/records", json=record(cell="A/B"))
    assert response.status_code == 422


def test_naive_timestamps_rejected(client):
    payload = record(cycle=1)
    payload["started_at"] = "2026-01-02T00:00:00"
    payload["ended_at"] = "2026-01-02T03:00:00"
    assert client.post("/records", json=payload).status_code == 422


def test_end_before_start_rejected(client):
    payload = record(cycle=1, start=ts(2, hour=5), end=ts(2, hour=1))
    assert client.post("/records", json=payload).status_code == 422


def test_offsets_normalised_to_utc(client):
    payload = record(cycle=1)
    payload["started_at"] = "2026-01-02T08:00:00+08:00"
    payload["ended_at"] = "2026-01-02T12:00:00+08:00"
    created = post_ok(client, "/records", payload)
    assert created["started_at"].startswith("2026-01-02T00:00:00")
    assert created["ended_at"].startswith("2026-01-02T04:00:00")


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------


def test_certificate_create_and_revoke(client):
    created = post_ok(client, "/certificates", cert("C1"))
    assert created["is_active"] is True
    revoked = post_ok(
        client,
        "/certificates/C1/revoke",
        {"reason": "bench recalibrated"},
        expected=200,
    )
    assert revoked["is_active"] is False
    assert revoked["revocation_reason"] == "bench recalibrated"
    again = client.post("/certificates/C1/revoke", json={"reason": "again"})
    assert again.status_code == 409
    assert again.json()["code"] == "certificate_already_revoked"


def test_duplicate_certificate_rejected(client):
    post_ok(client, "/certificates", cert("C1"))
    duplicate = client.post("/certificates", json=cert("C1", valid_from=ts(1)))
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "certificate_exists"


def test_revoke_unknown_certificate_404(client):
    response = client.post("/certificates/NOPE/revoke", json={"reason": "x"})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Preview: eligibility rules
# ---------------------------------------------------------------------------


def test_preview_ratios_and_baseline(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(client, "/records", record(cycle=1, capacity="100"))
    post_ok(client, "/records", record(cycle=2, capacity="95"))
    post_ok(client, "/records", record(cycle=3, capacity="90.5"))

    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    cell = preview["cells"][0]
    assert cell["baseline_cycle_index"] == 1
    assert [p["cycle_index"] for p in cell["points"]] == [1, 2, 3]
    assert [p["capacity_ratio"] for p in cell["points"]] == [
        "1.000000000000",
        "0.950000000000",
        "0.905000000000",
    ]
    assert [p["is_baseline"] for p in cell["points"]] == [True, False, False]
    assert all(p["certificate_no"] == "C1" for p in cell["points"])


def test_preview_excludes_cycle_outside_certificate_window(client):
    # Certificate starts after cycle 1 ends but covers cycles 2 and 3.
    post_ok(client, "/certificates", cert("C1", valid_from=ts(3)))
    post_ok(client, "/records", record(cycle=1, capacity="100"))
    post_ok(client, "/records", record(cycle=2, capacity="96"))
    post_ok(client, "/records", record(cycle=3, capacity="92"))

    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    cell = preview["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [2, 3]
    assert cell["baseline_cycle_index"] == 2
    assert [p["capacity_ratio"] for p in cell["points"]] == [
        "1.000000000000",
        "0.958333333333",
    ]
    assert cell["excluded_cycles"][0]["cycle_index"] == 1
    assert (
        cell["excluded_cycles"][0]["reason"]
        == "certificate_does_not_cover_full_discharge"
    )


def test_preview_requires_certificate_to_cover_whole_discharge(client):
    # Cycle 2 starts inside C1's validity but ends after it expires.
    post_ok(
        client, "/certificates", cert("C1", valid_from=ts(0), valid_to=ts(3, hour=1))
    )
    post_ok(client, "/records", record(cycle=1, capacity="100"))
    post_ok(client, "/records", record(cycle=2, capacity="96"))

    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [1]
    assert cell["excluded_cycles"][0]["cycle_index"] == 2


def test_preview_without_any_certificate_excludes_all(client):
    post_ok(client, "/records", record(cycle=1))
    post_ok(client, "/records", record(cycle=2))
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert cell["points"] == []
    assert cell["baseline_cycle_index"] is None
    assert cell["basis_digest"] is None
    assert {e["reason"] for e in cell["excluded_cycles"]} == {"no_active_certificate"}


def test_preview_excludes_when_covering_certificate_revoked(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(client, "/certificates", cert("C2", valid_from=ts(30), valid_to=ts(60)))
    post_ok(client, "/records", record(cycle=1))
    post_ok(
        client, "/certificates/C1/revoke", {"reason": "bad calibration"}, expected=200
    )
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert cell["points"] == []
    assert cell["excluded_cycles"][0]["reason"] == "certificate_revoked"


def test_preview_matches_only_requested_condition(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(
        client, "/records", record(cycle=1, temp="25.0", crate="1.0", capacity="100")
    )
    post_ok(
        client, "/records", record(cycle=2, temp="45.0", crate="1.0", capacity="80")
    )
    post_ok(
        client, "/records", record(cycle=3, temp="25.0", crate="0.5", capacity="101")
    )

    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.00", "c_rate": "1.000"},
        expected=200,
    )["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [1]


def test_preview_handles_multiple_cells_and_benches(client):
    post_ok(client, "/certificates", cert("C1", "BENCH-1"))
    post_ok(client, "/certificates", cert("C2", "BENCH-2"))
    post_ok(client, "/records", record("CELL-A", 1, "BENCH-1", capacity="100"))
    post_ok(client, "/records", record("CELL-A", 2, "BENCH-2", capacity="90"))
    post_ok(client, "/records", record("CELL-B", 1, "BENCH-2", capacity="50"))
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    cells = {c["cell_id"]: c for c in preview["cells"]}
    assert set(cells) == {"CELL-A", "CELL-B"}
    assert [p["certificate_no"] for p in cells["CELL-A"]["points"]] == ["C1", "C2"]
    assert cells["CELL-A"]["points"][1]["capacity_ratio"] == "0.900000000000"
    assert cells["CELL-B"]["baseline_cycle_index"] == 1


def test_preview_uses_latest_revision_only(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(client, "/records", record(cycle=1, capacity="100"))
    post_ok(client, "/records", record(cycle=2, capacity="95"))
    put_ok(client, "/records/CELL-A/cycles/2", record(cycle=2, capacity="90"))
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    cycle2 = next(p for p in cell["points"] if p["cycle_index"] == 2)
    assert cycle2["capacity_ah"] == "90.000000"
    assert cycle2["record_revision"] == 2
    assert cycle2["capacity_ratio"] == "0.900000000000"


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def test_sign_returns_full_basis(client):
    digest = make_curve(client)
    response = sign(client, "CELL-A", digest)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    assert body["version"] == 1
    assert body["baseline_cycle_index"] == 1
    assert body["basis_digest"] == digest
    assert [p["capacity_ratio"] for p in body["points"]] == [
        "1.000000000000",
        "0.990000000000",
    ]


def test_sign_is_idempotent_for_unchanged_basis(client):
    digest = make_curve(client)
    first = sign(client, "CELL-A", digest).json()
    second = sign(client, "CELL-A", digest)
    assert second.status_code == 200
    assert second.json()["version"] == first["version"]
    assert second.json()["created"] is False


def test_sign_rejects_stale_digest(client):
    digest = make_curve(client)
    post_ok(client, "/records", record(cycle=3, capacity="98"))
    response = sign(client, "CELL-A", digest)
    assert response.status_code == 409
    assert response.json()["code"] == "basis_changed"


def test_sign_rejects_correction_after_preview(client):
    digest = make_curve(client)
    put_ok(client, "/records/CELL-A/cycles/2", record(cycle=2, capacity="98"))
    response = sign(client, "CELL-A", digest)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "basis_changed"
    assert body["detail"]["current_basis_digest"] != digest
    # The current (post-correction) basis is reported so the caller can see
    # what changed without trusting a stale digest.
    cycle2 = next(
        q for q in body["detail"]["current_qualifying"] if q["cycle_index"] == 2
    )
    assert cycle2["record_revision"] == 2


def test_sign_rejects_revoked_certificate_after_preview(client):
    digest = make_curve(client)
    post_ok(
        client,
        "/certificates/CERT-1/revoke",
        {"reason": "out of tolerance"},
        expected=200,
    )
    response = sign(client, "CELL-A", digest)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "no_qualifying_cycles"
    assert {e["reason"] for e in body["detail"]["excluded"]} == {"certificate_revoked"}


def test_sign_with_no_qualifying_cycles(client):
    post_ok(client, "/records", record(cycle=1))
    digest = "0" * 64
    response = sign(client, "CELL-A", digest)
    assert response.status_code == 409
    assert response.json()["code"] == "no_qualifying_cycles"


def test_sign_unknown_cell(client):
    response = sign(client, "NOPE", "0" * 64)
    assert response.status_code == 409
    assert response.json()["code"] == "no_qualifying_cycles"


def test_bad_digest_format_is_422(client):
    response = sign(client, "CELL-A", "not-a-digest")
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Retrieval by version
# ---------------------------------------------------------------------------


def test_get_curve_by_version_roundtrip(client):
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    fetched = client.get(f"/curves/{signed['version']}")
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["basis_digest"] == digest
    assert body["validity"]["is_current"] is True
    assert body["points"] == signed["points"]
    assert client.get("/curves/999").status_code == 404


def test_list_curves(client):
    digest = make_curve(client)
    sign(client, "CELL-A", digest)
    listing = client.get("/curves").json()
    assert len(listing) == 1
    assert listing[0]["version"] == 1
    assert listing[0]["cell_id"] == "CELL-A"


# ---------------------------------------------------------------------------
# Post-signing invalidation
# ---------------------------------------------------------------------------


def test_signed_curve_invalid_after_relevant_correction(client):
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()

    put_ok(client, "/records/CELL-A/cycles/2", record(cycle=2, capacity="97"))
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is False
    assert body["validity"]["basis_matches_current"] is False
    assert body["points"][1]["capacity_ah"] == "99.000000"  # signed values are frozen
    assert any(i["type"] == "record_corrected" for i in body["validity"]["issues"])


def test_new_cycle_at_other_condition_keeps_curve_valid(client):
    # A cycle recorded at a different condition is not part of this curve's
    # qualifying list, so the signature remains current.
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    post_ok(
        client,
        "/records",
        record(cycle=3, temp="45.0", crate="1.0", capacity="70"),
    )
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is True


def test_new_unrelated_cycle_at_other_condition_keeps_curve_valid(client):
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    post_ok(
        client, "/records", record(cycle=4, temp="10.0", crate="1.0", capacity="102")
    )
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is True
    assert body["validity"]["issues"] == []


def test_adding_cycle_at_same_condition_invalidates_basis(client):
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    post_ok(client, "/records", record(cycle=3, capacity="98"))
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is False
    assert any(i["cycle_index"] == 3 for i in body["validity"]["issues"])


def test_certificate_revocation_invalidates_signed_curve(client):
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    post_ok(
        client, "/certificates/CERT-1/revoke", {"reason": "audit finding"}, expected=200
    )
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is False
    assert any(i["type"] == "certificate_revoked" for i in body["validity"]["issues"])


def test_supplementary_overlapping_certificate_keeps_earlier_basis(client):
    # The earliest-issued covering certificate is cited, so filing a second
    # certificate for the same bench later does not disturb the signature.
    digest = make_curve(client)
    signed = sign(client, "CELL-A", digest).json()
    post_ok(client, "/certificates", cert("CERT-2", valid_from=ts(1), valid_to=ts(40)))
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is True
    assert [p["certificate_no"] for p in body["points"]] == ["CERT-1", "CERT-1"]


def test_adding_a_certificate_covering_a_previously_excluded_cycle_changes_basis(
    client,
):
    # Cycle 2 is excluded while its discharge is outside certificate coverage.
    # Extending coverage with a new certificate makes it qualify, which changes
    # the qualifying list and invalidates the signature.
    post_ok(
        client, "/certificates", cert("CERT-EARLY", valid_from=ts(0), valid_to=ts(3))
    )
    post_ok(client, "/records", record(cycle=1, capacity="100"))
    post_ok(client, "/records", record(cycle=2, capacity="99"))
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    cell = preview["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [1]
    signed = sign(client, "CELL-A", cell["basis_digest"]).json()

    post_ok(
        client, "/certificates", cert("CERT-LATE", valid_from=ts(3), valid_to=ts(60))
    )
    body = client.get(f"/curves/{signed['version']}").json()
    assert body["validity"]["is_current"] is False
    assert any(
        i["type"] == "basis_changed" and i["cycle_index"] == 2
        for i in body["validity"]["issues"]
    )


# ---------------------------------------------------------------------------
# Batch signing
# ---------------------------------------------------------------------------


def test_batch_sign_atomic_success(client):
    post_ok(client, "/certificates", cert("C1"))
    for cell in ("CELL-A", "CELL-B"):
        post_ok(client, "/records", record(cell, 1, capacity="100"))
        post_ok(client, "/records", record(cell, 2, capacity="90"))
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    digests = {c["cell_id"]: c["basis_digest"] for c in preview["cells"]}
    response = client.post(
        "/curves/sign-batch",
        json={
            "temperature_c": "25.0",
            "c_rate": "1.0",
            "expected_basis_digest_by_cell": digests,
        },
    )
    assert response.status_code == 201, response.text
    curves = response.json()["curves"]
    assert {c["cell_id"] for c in curves} == {"CELL-A", "CELL-B"}
    assert len({c["version"] for c in curves}) == 2


def test_batch_sign_aborts_entirely_on_one_stale_digest(client):
    post_ok(client, "/certificates", cert("C1"))
    for cell in ("CELL-A", "CELL-B"):
        post_ok(client, "/records", record(cell, 1, capacity="100"))
        post_ok(client, "/records", record(cell, 2, capacity="90"))
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )
    digests = {c["cell_id"]: c["basis_digest"] for c in preview["cells"]}
    # Change CELL-B after preview; CELL-A alone would still sign cleanly.
    put_ok(client, "/records/CELL-B/cycles/2", record("CELL-B", 2, capacity="80"))
    response = client.post(
        "/curves/sign-batch",
        json={
            "temperature_c": "25.0",
            "c_rate": "1.0",
            "expected_basis_digest_by_cell": digests,
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "basis_changed"
    assert client.get("/curves").json() == []


# ---------------------------------------------------------------------------
# Numeric precision
# ---------------------------------------------------------------------------


def test_ratio_precision_is_twelve_decimal_places(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(client, "/records", record(cycle=1, capacity="100.000000"))
    post_ok(client, "/records", record(cycle=2, capacity="66.666667"))
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    ratio = cell["points"][1]["capacity_ratio"]
    # 66.666667 / 100.000000 = 0.66666667 exactly; the string response keeps
    # all 12 decimal places instead of collapsing to a float.
    assert ratio == "0.666666670000"
    assert cell["points"][1]["capacity_ah"] == "66.666667"


def test_condition_scale_is_enforced(client):
    post_ok(client, "/certificates", cert("C1"))
    # Stored conditions are canonical to 3 dp / 4 dp; finer input is a 422
    # rather than being silently rounded to a different condition.
    assert (
        client.post("/records", json=record(cycle=1, temp="25.0001")).status_code == 422
    )
    assert (
        client.post("/records", json=record(cycle=1, crate="1.00001")).status_code
        == 422
    )
    # Equivalent spellings of the same decimal are accepted and match.
    post_ok(client, "/records", record(cycle=1, temp="25.000", crate="1.00"))
    cell = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "25.0", "c_rate": "1.0"},
        expected=200,
    )["cells"][0]
    assert [p["cycle_index"] for p in cell["points"]] == [1]


def test_condition_mismatch_yields_no_cells(client):
    post_ok(client, "/certificates", cert("C1"))
    post_ok(client, "/records", record(cycle=1, temp="25.0", crate="1.0"))
    preview = post_ok(
        client,
        "/curves/preview",
        {"temperature_c": "45.0", "c_rate": "1.0"},
        expected=200,
    )
    assert preview["cells"] == []
