#!/usr/bin/env bash
# Preview under concurrent writes, and bench-scoped certificate reads.
#
# With Compose running:
#   docker compose cp examples/seed_preview_demo.py api:/app/seed_preview_demo.py
#   docker compose exec -T api python /app/seed_preview_demo.py
#   BASE_URL=http://127.0.0.1:8000 ./examples/demo_preview.sh
#
# Locally (server and shell share ./data/lab.db):
#   DATABASE_URL=sqlite:///./data/lab.db ./examples/demo_preview.sh
#
# Demonstrates:
#   * POST /curves/preview answers from one committed snapshot while records
#     are corrected and certificates are supplemented/revoked concurrently;
#   * only certificates of benches involved in the batch are read (a large
#     corpus of unrelated certificates does not change the timing);
#   * the returned basis_digest still signs, and a preview taken before the
#     concurrent change keeps the old (still coherent) basis.
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
JQ() { jq -r "$@"; }
say() { printf '\n=== %s ===\n' "$1"; }

say "health"
curl -fsS "$BASE_URL/health" | jq .

say "seed bulk batch + unrelated certificate corpus (idempotent)"
# The seed writes through the same SQLite file the API reads.  Inside the api
# container DATABASE_URL is already set; locally it defaults to the service's
# ./data/lab.db.
if [ -z "${DATABASE_URL:-}" ]; then
  export DATABASE_URL="sqlite:///./data/lab.db"
fi
python3 examples/seed_preview_demo.py

say "preview the batch; time it and count cells/points"
START=$(date +%s%N)
PREVIEW=$(curl -fsS -X POST "$BASE_URL/curves/preview" \
  -H 'content-type: application/json' \
  -d '{"temperature_c": "25.0", "c_rate": "1.0"}')
END=$(date +%s%N)
echo "elapsed_ms=$(( (END - START) / 1000000 ))"
echo "$PREVIEW" | jq '{
  cells: (.cells | length),
  points: ([.cells[].points[]] | length),
  excluded: ([.cells[].excluded_cycles[]] | length)
}'

say "SNAP-CELL-GAP is excluded (its only certificate ends before the discharge)"
echo "$PREVIEW" | jq '.cells[] | select(.cell_id == "SNAP-CELL-GAP") | {baseline_cycle_index, excluded_cycles}'

say "start a preview, then correct + supplement + revoke while it is running"
# A single big batch keeps the preview busy for a few hundred milliseconds; the
# writes below happen from separate connections while it reads.  Each writer
# records its completion time so the demo can prove they really overlapped.
WRITE_LOG=$(mktemp)
(
  sleep 0.15
  curl -fsS -X PUT "$BASE_URL/records/SNAP-CELL-A/cycles/1" \
    -H 'content-type: application/json' \
    -d '{
          "cell_id": "SNAP-CELL-A", "cycle_index": 1, "bench_id": "SNAP-BENCH-A",
          "started_at": "2026-01-01T01:00:00Z", "ended_at": "2026-01-01T04:00:00Z",
          "temperature_c": "25.0", "c_rate": "1.0", "capacity_ah": "99.500000"
        }' > /dev/null
  echo "correction $(date +%s%N)" >> "$WRITE_LOG"
) &
CORRECTOR=$!
(
  curl -fsS -X POST "$BASE_URL/certificates" \
    -H 'content-type: application/json' \
    -d '{
          "certificate_no": "SNAP-CERT-GAP-SUPPLEMENT",
          "bench_id": "SNAP-BENCH-GAP",
          "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2026-12-31T23:59:59Z"
        }' > /dev/null
  echo "supplement $(date +%s%N)" >> "$WRITE_LOG"
  curl -fsS -X POST "$BASE_URL/certificates/SNAP-CERT-A/revoke" \
    -H 'content-type: application/json' -d '{"reason": "demo revocation"}' > /dev/null
  echo "revocation $(date +%s%N)" >> "$WRITE_LOG"
) &
CERT_WRITER=$!

PREVIEW_START=$(date +%s%N)
DURING=$(curl -fsS -X POST "$BASE_URL/curves/preview" \
  -H 'content-type: application/json' \
  -d '{"temperature_c": "25.0", "c_rate": "1.0"}')
PREVIEW_END=$(date +%s%N)
wait "$CORRECTOR" "$CERT_WRITER"

echo "preview window: ${PREVIEW_START} .. ${PREVIEW_END}"
cat "$WRITE_LOG"
while read -r label stamp; do
  if [ "$stamp" -le "$PREVIEW_START" ] || [ "$stamp" -ge "$PREVIEW_END" ]; then
    echo "UNEXPECTED: $label completed outside the in-flight preview window"
    exit 1
  fi
done < "$WRITE_LOG"
rm -f "$WRITE_LOG"
echo "OK: all three writes committed while the preview request was in flight"

echo "preview running during those writes:"
echo "$DURING" | jq '.cells[] | select(.cell_id | startswith("SNAP")) | {
  cell_id,
  baseline_cycle_index,
  points: [.points[] | {cycle_index, record_revision, certificate_no, capacity_ah}],
  excluded: [.excluded_cycles[] | {cycle_index, record_revision, reason}]
}'

# The in-flight preview must show the *pre-write* state: revision 1 of the
# corrected cycle, SNAP-CERT-A still active and SNAP-CELL-GAP still excluded.
if [ "$(echo "$DURING" | jq -r '.cells[] | select(.cell_id == "SNAP-CELL-A") | .points[0].record_revision')" != "1" ]; then
  echo "UNEXPECTED: the in-flight preview saw the concurrent correction"
  exit 1
fi
if [ "$(echo "$DURING" | jq -r '.cells[] | select(.cell_id == "SNAP-CELL-A") | .excluded_cycles | length')" != "0" ]; then
  echo "UNEXPECTED: the in-flight preview saw the concurrent revocation"
  exit 1
fi
if [ "$(echo "$DURING" | jq -r '.cells[] | select(.cell_id == "SNAP-CELL-GAP") | .points | length')" != "0" ]; then
  echo "UNEXPECTED: the in-flight preview saw the concurrent supplementary certificate"
  exit 1
fi
echo "OK: in-flight preview shows the pre-write snapshot (revision 1, SNAP-CERT-A active, gap excluded)"

say "same preview after the writes: the snapshot above is unchanged, a fresh one moves"
AFTER=$(curl -fsS -X POST "$BASE_URL/curves/preview" \
  -H 'content-type: application/json' \
  -d '{"temperature_c": "25.0", "c_rate": "1.0"}')
echo "$AFTER" | jq '.cells[] | select(.cell_id | startswith("SNAP")) | {
  cell_id,
  baseline_cycle_index,
  points: [.points[] | {cycle_index, record_revision, certificate_no, capacity_ah}],
  excluded: [.excluded_cycles[] | {cycle_index, record_revision, reason}]
}'

if [ "$(echo "$DURING" | jq -c '[.cells[] | select(.cell_id | startswith("SNAP")) | {cell_id, points, excluded_cycles}]')" = \
     "$(echo "$AFTER" | jq -c '[.cells[] | select(.cell_id | startswith("SNAP")) | {cell_id, points, excluded_cycles}]')" ]; then
  echo "UNEXPECTED: the later preview did not see the concurrent writes"
  exit 1
fi
echo "OK: the in-flight preview used the snapshot from its start; the later one sees the writes"

say "unchanged batch basis still signs (digest from the preview just taken)"
DIGEST=$(echo "$AFTER" | jq -r '.cells[] | select(.cell_id == "BULK-B000-CELL") | .basis_digest')
curl -fsS -X POST "$BASE_URL/curves/sign" \
  -H 'content-type: application/json' \
  -d "{\"cell_id\": \"BULK-B000-CELL\", \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"expected_basis_digest\": \"$DIGEST\"}" \
  | jq '{version, cell_id, created, baseline_cycle_index, points: (.points | length)}'

say "a digest from the pre-write snapshot no longer signs SNAP-CELL-A"
OLD_DIGEST=$(echo "$DURING" | jq -r '.cells[] | select(.cell_id == "SNAP-CELL-A") | .basis_digest')
curl -sS -o /tmp/snap-sign.json -w 'HTTP %{http_code}\n' -X POST "$BASE_URL/curves/sign" \
  -H 'content-type: application/json' \
  -d "{\"cell_id\": \"SNAP-CELL-A\", \"temperature_c\": \"25.0\", \"c_rate\": \"1.0\", \"expected_basis_digest\": \"$OLD_DIGEST\"}"
jq '{code, current_basis_digest: .detail.current_basis_digest, current_qualifying: .detail.current_qualifying}' /tmp/snap-sign.json

echo
echo "Preview demo finished."
