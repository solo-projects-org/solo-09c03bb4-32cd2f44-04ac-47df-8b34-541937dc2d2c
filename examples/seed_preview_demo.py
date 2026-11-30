"""Seed data for examples/demo_preview.sh (bulk batch + unrelated decoys).

Run against the same database the API is using:

    DATABASE_URL=sqlite:///./data/lab.db python3 examples/seed_preview_demo.py

or, with the Compose service running:

    docker compose exec -T api python - < examples/seed_preview_demo.py

The seed is idempotent: it does nothing if certificate SNAP-CERT already
exists.  Sizes can be tuned with DEMO_BULK_BENCHES / DEMO_BULK_CYCLES /
DEMO_DECOY_BENCHES / DEMO_DECOY_CERTS.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Allow `python3 examples/seed_preview_demo.py` from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.models import Certificate, DischargeRecord

BASE = datetime(2026, 1, 1, tzinfo=UTC)
YEAR = BASE + timedelta(days=365)

BULK_BENCHES = int(os.getenv("DEMO_BULK_BENCHES", "30"))
BULK_CYCLES = int(os.getenv("DEMO_BULK_CYCLES", "500"))
DECOY_BENCHES = int(os.getenv("DEMO_DECOY_BENCHES", "200"))
DECOY_CERTS = int(os.getenv("DEMO_DECOY_CERTS", "50"))


def add_snap_scenario(session) -> None:
    """Insert the wide, small scenario used by the concurrent-write demo.

    800 discharges on each of two SNAP benches keep a preview in the
    certificate-selection pass for a while without making the seed slow; the
    GAP cell stays excluded until a supplementary certificate is filed.
    """
    for suffix, bench, cycle_count in (
        ("A", "SNAP-BENCH-A", 800),
        ("B", "SNAP-BENCH-B", 800),
    ):
        session.add(
            Certificate(
                certificate_no=f"SNAP-CERT-{suffix}",
                bench_id=bench,
                valid_from=BASE,
                valid_to=YEAR,
            )
        )
        for cycle in range(1, cycle_count + 1):
            started = BASE + timedelta(days=cycle - 1)
            session.add(
                DischargeRecord(
                    cell_id=f"SNAP-CELL-{suffix}",
                    cycle_index=cycle,
                    revision=1,
                    bench_id=bench,
                    started_at=started,
                    ended_at=started + timedelta(hours=3),
                    temperature_c=25,
                    c_rate=1,
                    capacity_ah=100,
                )
            )
    # Cell whose discharge is outside its only certificate: excluded until
    # a supplementary certificate is filed during the preview.
    session.add(
        Certificate(
            certificate_no="SNAP-CERT-GAP",
            bench_id="SNAP-BENCH-GAP",
            valid_from=BASE,
            valid_to=BASE + timedelta(days=31),
        )
    )
    session.add(
        DischargeRecord(
            cell_id="SNAP-CELL-GAP",
            cycle_index=1,
            revision=1,
            bench_id="SNAP-BENCH-GAP",
            started_at=BASE + timedelta(days=60),
            ended_at=BASE + timedelta(days=60, hours=3),
            temperature_c=25,
            c_rate=1,
            capacity_ah=91,
        )
    )
    session.flush()


def main() -> int:
    init_db()
    session = SessionLocal()
    try:
        if session.scalars(
            select(Certificate).where(Certificate.certificate_no == "BULK-B000-CERT")
        ).first():
            print("bulk seed data already present; nothing to do")
        else:
            certificates: list[Certificate] = []
            records: list[DischargeRecord] = []

            # A wide batch: each bench has one covering certificate and many
            # discharges, so the preview takes long enough to overlap a writer.
            for bench_index in range(BULK_BENCHES):
                bench = f"BULK-B{bench_index:03d}"
                certificates.append(
                    Certificate(
                        certificate_no=f"{bench}-CERT",
                        bench_id=bench,
                        valid_from=BASE,
                        valid_to=YEAR,
                    )
                )
                for cycle in range(1, BULK_CYCLES + 1):
                    started = BASE + timedelta(days=cycle - 1)
                    records.append(
                        DischargeRecord(
                            cell_id=f"{bench}-CELL",
                            cycle_index=cycle,
                            revision=1,
                            bench_id=bench,
                            started_at=started,
                            ended_at=started + timedelta(hours=3),
                            temperature_c=25,
                            c_rate=1,
                            capacity_ah=100,
                        )
                    )

            # Benches never touched by the preview, with many certificates:
            # these must not be read at all by POST /curves/preview.
            for bench_index in range(DECOY_BENCHES):
                bench = f"DECOY-B{bench_index:03d}"
                for cert_index in range(DECOY_CERTS):
                    certificates.append(
                        Certificate(
                            certificate_no=f"{bench}-C{cert_index}",
                            bench_id=bench,
                            valid_from=BASE + timedelta(days=cert_index),
                            valid_to=YEAR,
                        )
                    )

            for start in range(0, len(records), 5000):
                session.add_all(records[start : start + 5000])
                session.flush()
            for start in range(0, len(certificates), 5000):
                session.add_all(certificates[start : start + 5000])
                session.flush()
            session.commit()
            print(
                f"seeded {len(records)} records and {len(certificates)} "
                f"certificates ({DECOY_BENCHES * DECOY_CERTS} on unrelated benches)"
            )

        # Re-runnable: the demo corrects one SNAP-CELL cycle, files a
        # supplementary certificate and revokes one, so undo those artifacts.
        for stale in session.scalars(
            select(Certificate).where(
                Certificate.certificate_no == "SNAP-CERT-GAP-SUPPLEMENT"
            )
        ):
            session.delete(stale)
        session.flush()
        for cell_id in ("SNAP-CELL-A", "SNAP-CELL-B"):
            rows = session.scalars(
                select(DischargeRecord)
                .where(DischargeRecord.cell_id == cell_id)
                .order_by(DischargeRecord.revision.desc())
            ).all()
            if not rows:
                continue
            # Older revisions point at newer rows; break the links before
            # removing them so the self-referencing foreign key stays valid.
            for row in rows[1:]:
                row.superseded_by = None
            session.flush()
            for row in rows[1:]:
                session.delete(row)
            session.flush()
            # Restore the first revision, not merely the newest one: the demo
            # asserts that an in-flight preview still cites revision 1.
            rows[0].superseded_by = None
            rows[0].capacity_ah = 100
            rows[0].revision = 1
        if not session.scalars(
            select(DischargeRecord).where(DischargeRecord.cell_id == "SNAP-CELL-A")
        ).first():
            add_snap_scenario(session)
        for number in ("SNAP-CERT-A", "SNAP-CERT-B"):
            certificate = session.scalars(
                select(Certificate).where(Certificate.certificate_no == number)
            ).first()
            if certificate is not None:
                certificate.revoked_at = None
                certificate.revocation_reason = None
        session.commit()
        print("SNAP scenario reset (SNAP-CERT-A/B active, SNAP-CELL-GAP uncovered)")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
