#!/usr/bin/env bash
# End-to-end demo against a running service.
#
#   docker compose up --build          # or: uvicorn app.main:app --port 8000
#   ./examples/demo.sh                 # BASE_URL=http://localhost:8000 by default
#
# Exercises: certificate, records, a correction before signing, preview,
# sign, retrieve by version, then a post-signing correction and a revocation
# to show the invalidity checks.
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
JQ() { jq -r "$@"; }
say() { printf '\n=== %s ===\n' "$1"; }

say "health"
curl -fsS "$BASE_URL/health" | jq .

say "certificate CERT-B1-2026 for BENCH-1, valid 2026-01-01..2026-12-31"
curl -fsS -X POST "$BASE_URL/certificates" \
  -H 'content-type: application/json' \
  -d '{
        "certificate_no": "CERT-B1-2026",
        "bench_id": "BENCH-1",
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_to": "2026-12-31T23:59:59Z"
      }' | jq .

say "record CELL-A cycles 1..3 at 25.0 C / 1.0C"
record_cycle() {
  curl -fsS -X POST "$BASE_URL/records" \
    -H 'content-type: application/json' \
    -d "{
          \"cell_id\": \"CELL-A\", \"cycle_index\": $1, \"bench_id\": \"BENCH-1\",
          \"started_at\": \"2026-03-0${1}T00:00:00Z\",
          \"ended_at\": \"2026-03-0${1}T03:00:00Z\",
          \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"capacity_ah\": \"$2\"
        }" | jq '{cell_id, cycle_index, revision, capacity_ah}'
}
record_cycle 1 100.000000
record_cycle 2 99.100000
record_cycle 3 97.800000

say "correct cycle 2 before signing (revision 2, 99.100000 -> 99.300000)"
curl -fsS -X PUT "$BASE_URL/records/CELL-A/cycles/2" \
  -H 'content-type: application/json' \
  -d '{
        "cell_id": "CELL-A", "cycle_index": 2, "bench_id": "BENCH-1",
        "started_at": "2026-03-02T00:00:00Z", "ended_at": "2026-03-02T03:00:00Z",
        "temperature_c": "25.0", "c_rate": "1.0", "capacity_ah": "99.300000"
      }' | jq '{record_id, revision, capacity_ah, is_current}'

say "revision history for cycle 2"
curl -fsS "$BASE_URL/records/CELL-A/cycles/2" | jq .

say "preview at 25.0 C / 1.0C (note the basis digest)"
PREVIEW=$(curl -fsS -X POST "$BASE_URL/curves/preview" \
  -H 'content-type: application/json' \
  -d '{"temperature_c": "25.0", "c_rate": "1.0"}')
echo "$PREVIEW" | jq '.cells[0] | {cell_id, baseline_cycle_index, basis_digest, points, excluded_cycles}'
DIGEST=$(echo "$PREVIEW" | JQ '.cells[0].basis_digest')

say "sign the reviewed basis"
SIGNED=$(curl -fsS -X POST "$BASE_URL/curves/sign-batch" \
  -H 'content-type: application/json' \
  -d "{
        \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\",
        \"expected_basis_digest_by_cell\": {\"CELL-A\": \"$DIGEST\"}
      }")
echo "$SIGNED" | jq '.curves[] | {version, cell_id, baseline_cycle_index, created, points: [.points[] | {cycle_index, record_revision, certificate_no, capacity_ah, capacity_ratio}]}'
VERSION=$(echo "$SIGNED" | JQ '.curves[0].version')

say "re-fetch signed curve by version $VERSION"
curl -fsS "$BASE_URL/curves/$VERSION" | jq '{version, cell_id, baseline_cycle_index, validity}'

say "sign again with the same digest -> idempotent, created=false"
curl -fsS -X POST "$BASE_URL/curves/sign" \
  -H 'content-type: application/json' \
  -d "{\"cell_id\": \"CELL-A\", \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"expected_basis_digest\": \"$DIGEST\"}" \
  | jq '{version, created}'

say "correct an unrelated record (CELL-B elsewhere) -> curve stays valid"
curl -fsS -X POST "$BASE_URL/records" \
  -H 'content-type: application/json' \
  -d '{
        "cell_id": "CELL-B", "cycle_index": 1, "bench_id": "BENCH-1",
        "started_at": "2026-04-01T00:00:00Z", "ended_at": "2026-04-01T03:00:00Z",
        "temperature_c": "45.0", "c_rate": "1.0", "capacity_ah": "88.000000"
      }' > /dev/null
curl -fsS "$BASE_URL/curves/$VERSION" | jq '{version, is_current: .validity.is_current, issues: .validity.issues}'

say "correct a used record (cycle 3) -> curve is no longer current"
curl -fsS -X PUT "$BASE_URL/records/CELL-A/cycles/3" \
  -H 'content-type: application/json' \
  -d '{
        "cell_id": "CELL-A", "cycle_index": 3, "bench_id": "BENCH-1",
        "started_at": "2026-03-03T00:00:00Z", "ended_at": "2026-03-03T03:00:00Z",
        "temperature_c": "25.0", "c_rate": "1.0", "capacity_ah": "97.000000"
      }' > /dev/null
curl -fsS "$BASE_URL/curves/$VERSION" | jq '{version, is_current: .validity.is_current, issues: .validity.issues}'

say "signing the old digest now fails with 409 basis_changed"
curl -sS -o /tmp/sign-409.json -w 'HTTP %{http_code}\n' -X POST "$BASE_URL/curves/sign" \
  -H 'content-type: application/json' \
  -d "{\"cell_id\": \"CELL-A\", \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"expected_basis_digest\": \"$DIGEST\"}"
cat /tmp/sign-409.json | jq '{
  code,
  message,
  current_basis_digest: .detail.current_basis_digest,
  current_baseline_cycle_index: .detail.current_baseline_cycle_index,
  current_qualifying: [.detail.current_qualifying[] | {cycle_index, record_revision}]
}'

say "re-preview and sign a new version"
NEW_DIGEST=$(curl -fsS -X POST "$BASE_URL/curves/preview" \
  -H 'content-type: application/json' \
  -d '{"temperature_c": "25.0", "c_rate": "1.0"}' | JQ '.cells[0].basis_digest')
curl -fsS -X POST "$BASE_URL/curves/sign" \
  -H 'content-type: application/json' \
  -d "{\"cell_id\": \"CELL-A\", \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"expected_basis_digest\": \"$NEW_DIGEST\"}" \
  | jq '{version, created, baseline_cycle_index, validity: .validity.is_current}'

say "revoke the certificate -> the new version becomes invalid as well"
curl -fsS -X POST "$BASE_URL/certificates/CERT-B1-2026/revoke" \
  -H 'content-type: application/json' -d '{"reason": "bench out of tolerance"}' | jq .
curl -fsS "$BASE_URL/curves" | jq '.[] | {version, cell_id, baseline_cycle_index}'
echo
echo "Demo finished."
