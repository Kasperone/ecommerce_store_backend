from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.crud.base import CRUDBase
from app.models.verification_token import VerificationToken


class CRUDVerificationToken(CRUDBase[VerificationToken, None, None]):  # pyright: ignore[reportInvalidTypeArguments] -- no Create/Update schemas; base CRUD methods unused for this model
    """CRUD operations for VerificationToken model"""

    def create_for_user(self, db: Session, *, user_id: int, hours: int = 24) -> VerificationToken:
        """
        Create a new verification token for a user

        Args:
            db: Database session
            user_id: User ID
            hours: Token validity in hours (default 24)

        Returns:
            Created VerificationToken object
        """
        token_str = VerificationToken.generate_token()
        expires_at = VerificationToken.get_expiration_time(hours=hours)

        db_obj = VerificationToken(token=token_str, user_id=user_id, expires_at=expires_at)
        db.add(db_obj)
        db.commit()
        db.refresh(db_obj)
        return db_obj

    def replace_for_user(
        self,
        db: Session,
        *,
        user_id: int,
        hours: int = 24,
    ) -> VerificationToken:
        """Atomically replace any existing verification tokens for ``user_id``
        with a brand-new one. Single transaction so concurrent
        ``/auth/resend-verification`` calls cannot leave two valid tokens for
        the same account (which would let the older one keep working after
        the user clicked the newer link).
        """
        token_str = VerificationToken.generate_token()
        expires_at = VerificationToken.get_expiration_time(hours=hours)

        db.query(VerificationToken).filter(VerificationToken.user_id == user_id).delete()
        db_obj = VerificationToken(
            token=token_str,
            user_id=user_id,
            expires_at=expires_at,
        )
        db.add(db_obj)
        db.commit()
        db.refresh(db_obj)
        return db_obj

    def get_by_token(self, db: Session, *, token: str) -> VerificationToken | None:
        """
        Get verification token by token string

        Args:
            db: Database session
            token: Token string

        Returns:
            VerificationToken object or None
        """
        return db.query(VerificationToken).filter(VerificationToken.token == token).first()

    def get_by_user_id(self, db: Session, *, user_id: int) -> VerificationToken | None:
        """
        Get the most recent verification token for a user

        Args:
            db: Database session
            user_id: User ID

        Returns:
            Most recent VerificationToken object or None
        """
        return (
            db.query(VerificationToken)
            .filter(VerificationToken.user_id == user_id)
            .order_by(VerificationToken.created_at.desc())
            .first()
        )

    def delete_by_token(self, db: Session, *, token: str) -> bool:
        """
        Delete verification token by token string

        Args:
            db: Database session
            token: Token string

        Returns:
            True if deleted, False if not found
        """
        db_obj = self.get_by_token(db, token=token)
        if db_obj:
            db.delete(db_obj)
            db.commit()
            return True
        return False

    def delete_by_user_id(self, db: Session, *, user_id: int) -> int:
        """
        Delete all verification tokens for a user

        Args:
            db: Database session
            user_id: User ID

        Returns:
            Number of tokens deleted
        """
        count = db.query(VerificationToken).filter(VerificationToken.user_id == user_id).delete()
        db.commit()
        return count

    def cleanup_expired(self, db: Session) -> int:
        """
        Delete all expired verification tokens

        ``expires_at`` is a naive UTC timestamp (see ``VerificationToken.is_expired``).
        Compare against naive UTC so the DELETE matches those rows, including
        ones already loaded in this session.

        Args:
            db: Database session

        Returns:
            Number of tokens deleted
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        count = db.query(VerificationToken).filter(VerificationToken.expires_at < now).delete()
        db.commit()
        return count

    def is_valid(self, db: Session, *, token: str) -> tuple[bool, str | None]:
        """
        Check if token is valid (exists and not expired)

        Args:
            db: Database session
            token: Token string

        Returns:
            Tuple of (is_valid, error_message)

        An expired token is deleted, together with every other expired
        verification token. Tokens that have not expired are left in place.
        """
        db_obj = self.get_by_token(db, token=token)

        if not db_obj:
            return False, "Invalid verification token"

        if db_obj.is_expired:
            # The verify-email route is the existing check for this table.
            # Drop every expired row when one is presented; live tokens stay.
            self.cleanup_expired(db)
            return False, "Verification token has expired"

        return True, None


verification_token = CRUDVerificationToken(VerificationToken)
