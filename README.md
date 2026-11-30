# Cell capacity-retention curve service

FastAPI + SQLite service that records discharge measurements, tracks bench
calibration certificates, and issues capacity-retention curves for a chosen
temperature and C-rate.

## Domain rules implemented

**Records.** One discharge per `(cell_id, cycle_index)`. Each record carries
bench, UTC start/end, temperature, C-rate and capacity. A correction never
mutates history: it inserts revision *n+1* and marks revision *n* as
superseded. `GET /records/{cell}/cycles/{n}` returns the whole chain.

**Certificates.** Certificates are per bench with a UTC validity window.
They can be added and revoked (with a reason), never deleted.

**Qualifying cycles at a condition** (`temperature_c`, `c_rate`):
the *current* revision of the record must match the requested condition, and
one single active certificate for that record's bench must cover the **whole**
discharge interval `[started_at, ended_at]` (both endpoints inclusive).
A cycle is excluded with a reason when no active certificate exists, when no
single certificate spans the discharge, or when the covering certificate was
revoked. Overlapping active certificates are resolved deterministically to the
earliest-issued one, so filing a supplementary certificate does not disturb an
already-signed basis.

**Preview reads.** `POST /curves/preview` reads discharges and certificates
from one pinned database snapshot: records may be filed or corrected and
certificates supplied or revoked while it runs, but the whole response reflects
the state committed when the request started. Certificates are only read for
the benches that appear in the batch, and each bench is resolved with one sweep
— `O((R + C + K) log(R + C + 1))` per bench, where `R` is that bench's
discharges in the batch, `C` its certificates and `K` the revoked certificate
numbers listed in its diagnostics. The digest covers only the basis, so a write
that does not touch a used record or certificate leaves it unchanged and it can
still be used to sign.

**Curve.** For each cell the qualifying cycle with the smallest cycle index is
the baseline; every point carries `capacity_ah`, `capacity_ratio` (exact decimal,
12 places), its record id + revision and the certificate number used.

**Signing.** `POST /curves/preview` returns a SHA-256 `basis_digest` over the
exact basis. `POST /curves/sign` (or `/curves/sign-batch`, atomic across cells)
requires that digest. If the qualifying list changed, a used record was
corrected, or a used certificate was revoked *between preview and signing*, the
request fails with `409 basis_changed` and the current basis for re-review is
returned. Unrelated corrections — other cells, other conditions, cycles that
were never in the basis — do not block a signature.

**After signing.** `GET /curves/{version}` returns the frozen curve plus a
`validity` block recomputed against current data:
`record_corrected`, `certificate_revoked`, `certificate_missing`,
`certificate_no_longer_covers`, `record_missing`, `basis_changed`.
The signed values themselves never change.

## Layout

```
app/models.py      ORM: append-only record revisions, certificates, signed curves
app/core.py        eligibility rules, per-bench certificate sweep, digest
app/services.py    record/certificate writes, conflict errors
app/db.py          engine, request session, pinned read snapshot
app/signing.py     preview, signing, post-signing validity checks
app/schemas.py     Pydantic request/response models
app/main.py        FastAPI routes
tests/             pytest suite against an isolated SQLite DB (WAL, as in prod)
examples/demo.sh          end-to-end request sequence
examples/demo_preview.sh  preview under concurrent writes; needs jq
examples/seed_preview_demo.py  bulk data for demo_preview.sh
```

## Run

```bash
docker compose up --build        # http://localhost:8000/docs
```

Locally without Docker:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --port 8000
pytest -q
```

## Try it

With the service running:

```bash
./examples/demo.sh                      # against http://localhost:8000
BASE_URL=http://127.0.0.1:8000 ./examples/demo.sh
```

The script adds a certificate, records three cycles, corrects one before
signing, previews, signs, re-fetches by version, shows an unrelated record not
affecting validity, corrects a used cycle (curve becomes stale), shows the
`409 basis_changed` on the old digest, re-signs version 2, and revokes the
certificate.

### Preview under concurrent writes

`examples/demo_preview.sh` seeds a ~15k-discharge batch plus 10k certificates on
unrelated benches, times a preview, then runs one preview while another
connection corrects a record, files a supplementary certificate and revokes a
certificate. It asserts:

* all three writes committed inside the preview's request window;
* the in-flight preview still shows the pre-write snapshot (old record
  revision, the certificate that is being revoked still cited, the gap cell
  still excluded);
* the next preview sees all three changes;
* the unchanged batch basis still signs with the digest just previewed, while
  the stale digest for the changed cell is rejected.

The demo is re-runnable (the seed resets its own scenario). Compose keeps the
database inside the container, so run the seed there too:

```bash
docker compose up --build
docker compose cp examples/seed_preview_demo.py api:/app/seed_preview_demo.py
docker compose exec -T api python /app/seed_preview_demo.py
BASE_URL=http://127.0.0.1:8000 ./examples/demo_preview.sh
```

(Locally without Docker, `DATABASE_URL=sqlite:///./data/lab.db
./examples/demo_preview.sh` works if the server uses the same file.)

## Notes

* Timestamps must carry an offset and are normalised to UTC.
* Decimal values are returned as exact strings (`"0.993000000000"`); capacity
  ratios are not representable as IEEE-754 doubles without loss.
* The database lives at `DATABASE_URL` (default `./data/lab.db`, Compose uses
  `sqlite:////data/lab.db` on a named volume).
