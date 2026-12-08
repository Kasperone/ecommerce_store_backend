"""Re-validate ageing VIES VAT-ID confirmations (external-cron entry point).

    python -m app.scripts.recheck_vies

OS cron can drive the re-check. Daily is plenty (confirmations age in days), e.g.:

    41 6 * * * cd <backend> && .venv/bin/python -m app.scripts.recheck_vies

``main`` is also what the in-app schedule calls when
``MAINTENANCE_SCHEDULER_ENABLED`` is true. That flag is off by default.

Exits 0 always — a disabled feature (``settings.VIES_ENABLED`` false) is a
healthy no-op, and per-company VIES outages are handled inside the service
(attempt recorded, skipped, retried next run). Never on the checkout path.
"""

import logging

from app.core.database import SessionLocal
from app.services.vies import recheck_stale_confirmations

logger = logging.getLogger("recheck_vies")


def main() -> None:
    # No-op once the process already has logging handlers (the app, or a prior run).
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    db = SessionLocal()
    try:
        count = recheck_stale_confirmations(db)
        logger.info("Done: re-checked %d VIES confirmation(s)", count)
    finally:
        db.close()


if __name__ == "__main__":
    main()
