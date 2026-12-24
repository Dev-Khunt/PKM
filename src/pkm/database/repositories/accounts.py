"""Repository for external chat accounts."""

from dataclasses import dataclass
from datetime import datetime
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pkm.database.models.sources import Account, Conversation
from pkm.domain.enums import Platform
from pkm.utils.dates import utc_now


@dataclass(frozen=True, slots=True)
class AccountCollectionOverview:
    """Summary of an account's latest collection health and conversation volume."""

    account_key: str
    platform: str
    display_name: str
    enabled: bool
    conversation_count: int
    last_collected_at: datetime | None
    last_collection_status: str | None


class AccountRepository:
    """Data access helpers for `accounts`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, account_id: str) -> Account | None:
        """Fetch an account by internal primary key."""
        return self._session.get(Account, account_id)

    def get_by_key(self, account_key: str) -> Account | None:
        """Fetch an account by its unique key."""
        stmt = select(Account).where(Account.account_key == account_key)
        return self._session.scalar(stmt)

    def list_enabled(self, platform: Platform | None = None) -> list[Account]:
        """List all enabled accounts, optionally filtered by platform."""
        stmt = select(Account).where(Account.enabled.is_(True))
        if platform is not None:
            stmt = stmt.where(Account.platform == platform.value)
        stmt = stmt.order_by(Account.account_key)
        return list(self._session.scalars(stmt))

    def upsert(
        self,
        *,
        account_key: str,
        platform: Platform,
        display_name: str,
        enabled: bool = True,
    ) -> Account:
        """Create or update an account record idempotently."""
        existing = self.get_by_key(account_key)
        if existing is not None:
            existing.platform = platform.value
            existing.display_name = display_name
            existing.enabled = enabled
            existing.updated_at = utc_now()
            self._session.flush()
            return existing

        account = Account(
            account_key=account_key,
            platform=platform.value,
            display_name=display_name,
            enabled=enabled,
        )
        self._session.add(account)
        self._session.flush()
        return account

    def list_collection_overviews(self) -> list[AccountCollectionOverview]:
        """Return per-account collection summaries without N+1 queries."""
        accounts = list(self._session.scalars(select(Account).order_by(Account.account_key.asc())))
        if not accounts:
            return []

        counts_stmt = select(Conversation.account_id, func.count()).group_by(
            Conversation.account_id
        )
        counts_by_acc = {
            str(acc_id): int(count) for acc_id, count in self._session.execute(counts_stmt)
        }

        ranked = (
            select(
                Conversation.account_id.label("account_id"),
                Conversation.last_collected_at.label("last_collected_at"),
                Conversation.collection_status.label("collection_status"),
                func.row_number()
                .over(
                    partition_by=Conversation.account_id,
                    order_by=(
                        Conversation.last_collected_at.desc(),
                        Conversation.id.desc(),
                    ),
                )
                .label("rn"),
            )
            .subquery()
        )
        latest_stmt = select(
            ranked.c.account_id,
            ranked.c.last_collected_at,
            ranked.c.collection_status,
        ).where(ranked.c.rn == 1)
        latest_by_acc: dict[str, tuple[datetime | None, str | None]] = {}
        for acc_id, last_collected_at, collection_status in self._session.execute(latest_stmt):
            latest_by_acc[str(acc_id)] = (
                cast(datetime | None, last_collected_at),
                str(collection_status) if collection_status is not None else None,
            )

        overviews: list[AccountCollectionOverview] = []
        for account in accounts:
            last_at, last_status = latest_by_acc.get(account.id, (None, None))
            overviews.append(
                AccountCollectionOverview(
                    account_key=account.account_key,
                    platform=account.platform,
                    display_name=account.display_name,
                    enabled=account.enabled,
                    conversation_count=counts_by_acc.get(account.id, 0),
                    last_collected_at=last_at,
                    last_collection_status=last_status,
                )
            )
        return overviews

