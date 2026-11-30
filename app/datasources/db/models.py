# SPDX-License-Identifier: FSL-1.1-MIT
import datetime
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, cast

from eth_typing import ABI
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Computed,
    DateTime,
    LargeBinary,
    Text,
    func,
    literal,
    update,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlmodel import (
    JSON,
    Column,
    Field,
    Relationship,
    SQLModel,
    UniqueConstraint,
    col,
    select,
)
from sqlmodel.sql._expression_select_cls import SelectBase

from .database import db_session

# JSON stored in ``Abi.abi_json``. ``Mapping`` accepts both plain dicts and the
# ``eth_typing`` ABI TypedDicts.
type AbiJson = Sequence[Mapping[str, Any]] | Mapping[str, Any]


class SqlQueryBase:
    @classmethod
    async def get_all(cls):
        result = await db_session.execute(select(cls))
        return result.scalars().all()

    async def _save(self):
        db_session.add(self)
        await db_session.flush()
        return self

    async def update(self):
        return await self._save()

    async def create(self):
        return await self._save()


class TimeStampedSQLModel(SQLModel):
    """
    An abstract base class model that provides self-updating
    ``created`` and ``modified`` fields.

    """

    created: datetime.datetime = Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        nullable=False,
        sa_type=DateTime(timezone=True),
        index=True,
    )

    modified: datetime.datetime = Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        nullable=False,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={
            "onupdate": lambda: datetime.datetime.now(datetime.UTC),
        },
    )


class AbiSource(SqlQueryBase, SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(nullable=False)
    url: str = Field(nullable=False)

    abis: list[Abi] = Relationship(back_populates="source")

    @classmethod
    async def get_or_create(cls, name: str, url: str) -> tuple[AbiSource, bool]:
        """
        Checks if an AbiSource with the given 'name' and 'url' exists.
        If found, returns it with False. If not, creates and returns it with True.

        :param name: The name to check or create.
        :param url: The URL to check or create.
        :return: A tuple containing the AbiSource object and a boolean indicating
                 whether it was created `True` or already exists `False`.
        """
        query = select(cls).where(cls.name == name, cls.url == url).limit(1)
        results = await db_session.execute(query)
        if result := results.scalars().first():
            return result, False
        else:
            new_item = cls(name=name, url=url)
            await new_item.create()
            return new_item, True

    @classmethod
    async def get_abi_source(cls, name: str):
        query = select(cls).where(cls.name == name).limit(1)
        results = await db_session.execute(query)
        if result := results.scalars().first():
            return result
        return None


class Abi(SqlQueryBase, TimeStampedSQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    abi_hash: bytes | None = Field(
        default=None,
        sa_column=Column(
            LargeBinary,
            Computed("sha256(abi_json::jsonb::text::bytea)", persisted=True),
            index=True,
            unique=True,
        ),
    )
    relevance: int | None = Field(nullable=False, default=0, index=True)
    abi_json: AbiJson = Field(sa_column=Column(JSON(none_as_null=True), nullable=False))
    source_id: int | None = Field(
        nullable=False, default=None, foreign_key="abisource.id"
    )

    source: AbiSource | None = Relationship(back_populates="abis")
    contracts: list[Contract] = Relationship(back_populates="abi")

    @classmethod
    async def get_last_inserted_id(cls) -> int | None:
        """
        :return: The `id` of the most recently inserted ABI, `None` if the table is empty.
        """
        results = await db_session.execute(
            select(cls.id).order_by(col(cls.id).desc()).limit(1)
        )
        if result := results.first():
            return result[0]
        return None

    @classmethod
    async def get_abis_sorted_by_relevance(cls) -> AsyncIterator[ABI]:
        """
        :return: Abi JSON, with the ones with less relevance first
        """
        result = await db_session.stream(
            select(cls.abi_json).order_by(col(cls.relevance))
        )
        async for (abi_json,) in result:
            yield cast(ABI, abi_json)

    @classmethod
    async def get_abis_with_id_greater_than(cls, last_id: int) -> AsyncIterator[ABI]:
        """
        Get ABI json for rows whose `id` is strictly greater than `last_id`.

        Using the autoincremental id as cursor instead of a timestamp avoids
        the edge case where two ABIs share the same `created` timestamp and
        the newer one would be permanently skipped by a strict `>` timestamp
        comparison.

        :param last_id: Exclusive lower bound on the `id` column.
        :return: Abi JSONs ordered by ascending `id`.
        """
        result = await db_session.stream(
            select(cls.abi_json)
            .where(col(cls.id) > last_id)
            .order_by(col(cls.id).asc())
        )
        async for (abi_json,) in result:
            yield cast(ABI, abi_json)

    async def create(self):
        return await self._save()

    @classmethod
    async def get_abi(
        cls,
        abi_json: AbiJson,
    ):
        """
        Checks if an Abi with the given 'abi_json' exists by matching the
        sha256 of its JSONB-normalised text form against the indexed
        `abi_hash` generated column. JSONB normalisation makes the hash
        stable regardless of key ordering in the input.

        :param abi_json: The ABI JSON to check.
        :return: The Abi object if it exists, or None if it doesn't.
        """
        computed_hash = func.sha256(
            sa_cast(
                sa_cast(sa_cast(literal(json.dumps(abi_json)), JSONB), Text),
                LargeBinary,
            )
        )
        query = select(cls).where(cls.abi_hash == computed_hash).limit(1)
        result = await db_session.execute(query)
        return result.scalars().first()

    @classmethod
    async def get_or_create_abi(
        cls,
        abi_json: AbiJson,
        source_id: int | None,
        relevance: int | None = 0,
    ) -> tuple[Abi, bool]:
        """
        Returns the existing Abi for the given 'abi_json' or creates a new one.
        Deduplication is enforced by the unique index on the generated abi_hash
        column; concurrent inserts are handled with INSERT ... ON CONFLICT DO
        NOTHING so the surrounding transaction is never rolled back.

        :param abi_json: The ABI JSON to check.
        :param relevance:
        :param source_id:
        :return: A tuple containing the Abi object and a boolean indicating
                 whether it was created `True` or already exists `False`.
        """
        insert_stmt = (
            insert(cls)
            .values(abi_json=abi_json, relevance=relevance, source_id=source_id)
            .on_conflict_do_nothing()
            .returning(cls)
        )
        result = await db_session.execute(insert_stmt)
        if abi := result.scalars().first():
            return abi, True
        return cast("Abi", await cls.get_abi(abi_json)), False


class Project(SqlQueryBase, SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    description: str = Field(nullable=False)
    logo_file: str = Field(nullable=False)
    contracts: list[Contract] = Relationship(back_populates="project")


class Contract(SqlQueryBase, TimeStampedSQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("address", "chain_id", name="address_chain_unique"),
    )

    id: int | None = Field(default=None, primary_key=True)
    address: bytes = Field(nullable=False, index=True)
    name: str | None = None
    display_name: str | None = None
    description: str | None = None
    trusted_for_delegate_call: bool = Field(nullable=False, default=False)
    implementation: bytes | None = None
    fetch_retries: int = Field(nullable=False, default=0)
    abi_id: int | None = Field(nullable=True, default=None, foreign_key="abi.id")
    abi: Abi | None = Relationship(
        back_populates="contracts", sa_relationship_kwargs={"lazy": "joined"}
    )
    project_id: int | None = Field(
        nullable=True, default=None, foreign_key="project.id"
    )
    project: Project | None = Relationship(
        back_populates="contracts", sa_relationship_kwargs={"lazy": "joined"}
    )
    chain_id: int = Field(default=None, sa_type=BigInteger)

    @classmethod
    def get_contracts_query(
        cls,
        address: bytes | None = None,
        chain_ids: list[int] | None = None,
        trusted_for_delegate_call: bool | None = None,
        only_with_abi: bool = False,
    ) -> SelectBase[Contract]:
        """
        Return a statement to get contracts with abi for the provided address and chain_id

        :param address:
        :param chain_ids: list of chain_ids, `None` for all chains
        :param trusted_for_delegate_call: only return contracts trusted for delegate call
        :param only_with_abi: only return contracts with ABI
        :return:
        """
        query = select(cls)
        if address:  # Filter by the provided address
            query = query.where(cls.address == address)

        if trusted_for_delegate_call is not None:
            query = query.where(
                cls.trusted_for_delegate_call == trusted_for_delegate_call
            )

        if chain_ids:
            query = query.where(col(cls.chain_id).in_(chain_ids))
        if only_with_abi:
            query = query.where(cls.abi_id.isnot(None))  # type: ignore

        # Sort by address
        query = query.order_by(col(cls.address), col(cls.chain_id))
        return query

    @classmethod
    async def get_contract(cls, address: bytes, chain_id: int):
        query = (
            select(cls).where(cls.address == address).where(cls.chain_id == chain_id)
        )
        results = await db_session.execute(query)
        if result := results.scalars().first():
            return result
        return None

    @classmethod
    async def get_or_create(
        cls,
        address: bytes,
        chain_id: int,
        **kwargs,
    ) -> tuple[Contract, bool]:
        """
        Update or create the given params.
        Handles concurrent inserts gracefully with INSERT ... ON CONFLICT DO
        NOTHING so the surrounding transaction is never rolled back.

        :param address:
        :param chain_id:
        :param kwargs:
        :return: A tuple containing the Contract object and a boolean indicating
                 whether it was created `True` or already exists `False`.
        """
        insert_stmt = (
            insert(cls)
            .values(address=address, chain_id=chain_id, **kwargs)
            .on_conflict_do_nothing()
            .returning(cls)
        )
        result = await db_session.execute(insert_stmt)
        if contract := result.scalars().first():
            return contract, True
        return cast("Contract", await cls.get_contract(address, chain_id)), False

    @classmethod
    async def get_abi_and_chain_id_by_contract_address(
        cls, address: bytes, preferred_chain_id: int | None
    ) -> tuple[ABI, int] | None:
        """
        :param address: Contract address
        :param preferred_chain_id: Chain whose contract is returned when it has an ABI
        :return: Json ABI and chain id of the contract with `address` on
            `preferred_chain_id`. If that chain has no contract with an ABI, or
            no chain is given, the ones of the contract with the lowest chain id.
            `None` if no contract with `address` has an ABI, or the ABI is empty.
        """
        contract_with_abi_query = (
            select(cls.abi_id, cls.chain_id)
            .where(cls.address == address)
            .where(col(cls.abi_id).is_not(None))
        )
        if preferred_chain_id is not None:
            contract_with_abi_query = contract_with_abi_query.order_by(
                (col(cls.chain_id) == preferred_chain_id).desc()
            )
        contract_with_abi = (
            contract_with_abi_query.order_by(col(cls.chain_id)).limit(1).subquery()
        )
        query = select(Abi.abi_json, contract_with_abi.c.chain_id).join(
            contract_with_abi, col(Abi.id) == contract_with_abi.c.abi_id
        )

        abi_json_and_chain_id = (await db_session.execute(query)).first()
        if abi_json_and_chain_id and abi_json_and_chain_id.abi_json:
            return (
                cast(ABI, abi_json_and_chain_id.abi_json),
                abi_json_and_chain_id.chain_id,
            )
        return None

    @classmethod
    async def _stream_address_chain_id_where(
        cls, *conditions: ColumnElement[bool]
    ) -> AsyncIterator[tuple[bytes, int]]:
        """
        Stream `SELECT address, chain_id FROM contract WHERE <conditions>`.

        Selects only the columns, to avoid loading the ABI of every contract.

        :param conditions: `WHERE` conditions, all of them must match
        :return: `(address, chain_id)` of every matching contract
        """
        query = select(cls.address, cls.chain_id).where(*conditions)
        result = await db_session.stream(query)
        async for address, chain_id in result:
            yield address, chain_id

    @classmethod
    def get_contracts_without_abi(
        cls, max_retries: int = 0
    ) -> AsyncIterator[tuple[bytes, int]]:
        """
        Fetches contracts without an ABI and at most `max_retries` fetch retries,
        streaming results in batches to reduce memory usage for large datasets.
        More information about streaming results can be found here:
        https://docs.sqlalchemy.org/en/20/core/connections.html#streaming-with-a-dynamically-growing-buffer-using-stream-results

        :param max_retries: maximum `fetch_retries` of a returned contract, inclusive
        :return: `(address, chain_id)` of every contract
        """
        return cls._stream_address_chain_id_where(
            col(cls.abi_id).is_(None), col(cls.fetch_retries) <= max_retries
        )

    @classmethod
    def get_proxy_contracts(cls) -> AsyncIterator[tuple[bytes, int]]:
        """
        Return all the contracts with implementation address, so proxy contracts.

        :return: `(address, chain_id)` of every proxy contract
        """
        return cls._stream_address_chain_id_where(col(cls.implementation).isnot(None))

    @classmethod
    async def update_contract_info(
        cls,
        address: bytes,
        name: str,
        display_name: str,
        trusted_for_delegate_call: bool | None = False,
        chain_id: int | None = None,
    ) -> int:
        """
        Update the contract metadata for all the chains, or only for `chain_id`

        :param address:
        :param name:
        :param display_name:
        :param trusted_for_delegate_call:
        :param chain_id: if provided, only the contract on this chain is updated
        :return: number of affected rows
        """
        query = update(cls).where(col(cls.address) == address)
        if chain_id is not None:
            query = query.where(col(cls.chain_id) == chain_id)
        query = query.values(
            name=name,
            display_name=display_name,
            trusted_for_delegate_call=trusted_for_delegate_call,
        )
        result = cast(CursorResult, await db_session.execute(query))
        await db_session.flush()
        return result.rowcount

    @classmethod
    async def reset_fetch_retries_without_abi(
        cls, chain_id: int, addresses: set[bytes]
    ) -> list[bytes]:
        """
        Set `fetch_retries` to 0 for the contracts in `addresses` without ABI on
        `chain_id`, so they are retried again.

        :param chain_id:
        :param addresses:
        :return: addresses of the updated contracts
        """
        query = (
            update(cls)
            .where(col(cls.chain_id) == chain_id)
            .where(col(cls.address).in_(addresses))
            .where(col(cls.abi_id).is_(None))
            .values(fetch_retries=0)
            .returning(col(cls.address))
        )
        result = await db_session.execute(query)
        await db_session.flush()
        return list(result.scalars().all())

    @classmethod
    async def exists_safe_contracts(cls, chain_id: int, addresses: set[bytes]) -> bool:
        """
        Check if all Safe contracts exist for the given chain_id.

        Args:
            chain_id: The chain ID to check.
            addresses: Set of Safe contract addresses to check.

        Returns:
            True if all Safe contracts exist for the chain, False otherwise.
        """
        if not addresses:
            return False

        query = (
            select(func.count())
            .select_from(cls)
            .where(cls.chain_id == chain_id)
            .where(col(cls.address).in_(addresses))
        )
        result = await db_session.execute(query)
        count = result.scalar()
        return count == len(addresses)
