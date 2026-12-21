# SPDX-License-Identifier: FSL-1.1-MIT
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from hexbytes import HexBytes
from pydantic import Field
from safe_eth.eth.utils import fast_is_checksum_address

from ..config import settings
from ..datasources.cache.redis import (
    get_cached_contract_response,
    set_cached_contract_response,
)
from ..datasources.db.database import POSTGRES_BIGINT_MAX
from ..services.contract import ContractService
from ..services.pagination import (
    GenericPagination,
    PaginatedResponse,
    PaginationQueryParams,
)
from ..utils import get_proxy_aware_url
from .models import ContractsPublic

ChainIdQuery = Annotated[int, Field(ge=0, le=POSTGRES_BIGINT_MAX)]

router = APIRouter(
    prefix="/contracts",
    tags=["contracts"],
)


@router.get(
    "",
    response_model=PaginatedResponse[ContractsPublic],
    summary="List all contracts",
    response_description="Paginated list of contracts",
    description="""Returns a **paginated** list of contracts, optionally filtered by `chain_ids` and the
    `trusted_for_delegate_call` flag.

    **Parameters:**
    - `chain_ids`: Filter contracts by specific chain IDs. Repeat the param to filter by multiple chains (e.g. `?chain_ids=1&chain_ids=137`).
    - `trusted_for_delegate_call`: Filter contracts by trusted delegate call flag.

    **Response:**
    - Paginated list of contracts matching the criteria.

    **Notes**
    - Pagination is controlled by `PaginationQueryParams` (`limit`, `offset`).
    - When `chain_ids` is provided, only contracts deployed on those chains are returned.
    """,
)
async def list_all_contracts(
    request: Request,
    pagination_params: Annotated[PaginationQueryParams, Depends()],
    chain_ids: Annotated[
        list[ChainIdQuery] | None,
        Query(
            description="Filter by chain IDs. Repeat to pass multiple values.",
        ),
    ] = None,
    trusted_for_delegate_call: Annotated[
        bool | None,
        Query(
            description="If true, only return contracts trusted for delegate calls. "
            "If false, only return those not trusted. Omit to return all.",
        ),
    ] = None,
) -> PaginatedResponse[ContractsPublic]:
    """
    Return a paginated list of contracts.

    They are optionally filtered by `chain_ids` and `trusted_for_delegate_call`.

    Pagination is controlled by `PaginationQueryParams` (`limit`, `offset`).
    When `chain_ids` is provided, only contracts deployed on those chains are returned.

    :param request:
    :param pagination_params: Pagination parameters.
    :param chain_ids: Filter contracts by specific chain IDs.
    :param trusted_for_delegate_call: Filter contracts by trusted delegate call flag.
    :return: Paginated list of contracts matching the criteria.
    """
    pagination = GenericPagination(pagination_params.limit, pagination_params.offset)
    contracts_service = ContractService(pagination=pagination)
    contracts_page, count = await contracts_service.get_contracts(
        chain_ids=chain_ids, trusted_for_delegate_call=trusted_for_delegate_call
    )
    return pagination.serialize(get_proxy_aware_url(request), contracts_page, count)


@router.get(
    "/{address}",
    response_model=PaginatedResponse[ContractsPublic],
    summary="List contracts for a checksummed address",
    response_description="Paginated list of contracts matching the provided address",
    description="""
    Return a **paginated** list of contracts that match the provided **EIP-55 checksummed** address.

    **Parameters:**
    - `address`: Contract address in checksum format (required).
    - `chain_ids`: List of chain IDs to filter contracts (optional).

    **Returns:**
    - Paginated response containing contracts matching the address.
    """,
)
async def list_contracts(
    request: Request,
    address: Annotated[
        str,
        Path(description="EIP-55 checksummed contract address."),
    ],
    pagination_params: Annotated[PaginationQueryParams, Depends()],
    chain_ids: Annotated[
        list[ChainIdQuery] | None,
        Query(
            description="Filter by chain IDs. Repeat to pass multiple values.",
        ),
    ] = None,
) -> PaginatedResponse[ContractsPublic] | Response:
    """
    Return a paginated list of contracts that match the provided EIP-55 checksummed address.

    :param request:
    :param address: Contract address in checksum format. (Required)
    :param pagination_params: Pagination query parameters.
    :param chain_ids: List of chain IDs to filter contracts. (Optional)
    :return: Paginated response containing contracts matching the address.
    """
    if not fast_is_checksum_address(address):
        raise HTTPException(status_code=400, detail="Address is not checksummed")

    # One chain holds at most one row per address, so with offset 0 the response
    # does not depend on `limit` or on the request URL.
    cache_chain_id = (
        chain_ids[0]
        if chain_ids and len(set(chain_ids)) == 1 and not pagination_params.offset
        else None
    )
    if cache_chain_id is not None:
        cached_response = await get_cached_contract_response(address, cache_chain_id)
        if cached_response:
            return Response(content=cached_response, media_type="application/json")

    pagination = GenericPagination(pagination_params.limit, pagination_params.offset)
    contracts_service = ContractService(pagination=pagination)
    contracts_page, count = await contracts_service.get_contracts(
        address=HexBytes(address), chain_ids=chain_ids
    )
    paginated_response = pagination.serialize(
        get_proxy_aware_url(request), contracts_page, count
    )
    if cache_chain_id is None:
        return paginated_response

    response_json = (
        PaginatedResponse[ContractsPublic]
        .model_validate(paginated_response)
        .model_dump_json(by_alias=True)
        .encode()
    )
    if count and len(response_json) <= settings.CONTRACT_CACHE_MAX_ENTRY_BYTES:
        await set_cached_contract_response(address, cache_chain_id, response_json)
    return Response(content=response_json, media_type="application/json")
