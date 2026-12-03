# SPDX-License-Identifier: FSL-1.1-MIT
from typing import cast

from eth_typing import Address
from fastapi import APIRouter, HTTPException

from app.config import settings
from app.routers.models import (
    DataDecodedPublic,
    DataDecoderInput,
    ParameterDecodedPublic,
)
from app.services.data_decoder import (
    DecodingLimitExceeded,
    get_data_decoder_service,
    is_data_decoder_ready,
)

router = APIRouter(
    prefix="/data-decoder",
    tags=["data decoder"],
)


@router.post(
    "",
    response_model=DataDecodedPublic,
    summary="Decode provided data",
    response_description="Decoded data if it can be decoded",
)
async def data_decoder(input_data: DataDecoderInput) -> DataDecodedPublic:
    """
    Decode provided data if there's a matching ABI on the database.

    Accuracy of the decoding can be:

    - *FULL_MATCH*: Matched contract address and chain id.
    - *PARTIAL_MATCH* Matched contract address, but not chain id.
    - *ONLY_FUNCTION_MATCH*: Matched function from another contract.
    - *NO_MATCH*: Selector cannot be decoded.

    Returns 422 when `data` is above the size limit, or when decoding it needs more
    work than its size allows.
    """
    if not is_data_decoder_ready():
        raise HTTPException(
            status_code=503,
            detail="Contract ABIs are still being loaded",
            headers={"Retry-After": str(settings.DECODER_LOAD_RETRY_SECONDS)},
        )

    data_decoder_service = await get_data_decoder_service()

    # Load new ABIs from the database (runs before decoding to ensure fresh ABIs)
    await data_decoder_service.load_new_abis()

    try:
        data_decoded = await data_decoder_service.get_data_decoded(
            input_data.data,
            address=cast(Address, input_data.to),
            chain_id=input_data.chain_id,
        )
    except DecodingLimitExceeded as exc:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "type": "decoding_limit_exceeded",
                    "loc": ["body", "data"],
                    "msg": "Data cannot be decoded within the decoding limits",
                }
            ],
        ) from exc
    if data_decoded is None:
        raise HTTPException(
            status_code=404, detail="Cannot find function selector to decode data"
        )

    decoding_accuracy = await data_decoder_service.get_decoding_accuracy(
        input_data.data,
        address=cast(Address, input_data.to),
        chain_id=input_data.chain_id,
    )
    return DataDecodedPublic(
        method=data_decoded["method"],
        parameters=cast(list[ParameterDecodedPublic], data_decoded["parameters"]),
        accuracy=decoding_accuracy,
    )
