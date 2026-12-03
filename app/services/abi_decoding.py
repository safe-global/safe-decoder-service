# SPDX-License-Identifier: FSL-1.1-MIT
"""
ABI decoding with a bound on the work done per input byte.

A canonical encoding reads every pointer and every static word of a dynamic tuple
twice (pointer validation and decode) and every other word once. Each pointer adds a
tail word that is read once, so decoding it never reads more than twice its size.
"""

import functools
from collections.abc import Sequence
from typing import Any

from eth_abi.decoding import ContextFramesBytesIO, TupleDecoder
from eth_abi.registry import is_base_tuple
from eth_abi.registry import registry as default_registry
from eth_typing import TypeStr

MAX_BYTES_READ_PER_INPUT_BYTE = 2


class AbiDecodingLimitExceeded(Exception):
    pass


class ReadLimitedBytesIO(ContextFramesBytesIO):
    """
    Decoding stream with a limit on the bytes read.

    It fails once the bytes read pass `MAX_BYTES_READ_PER_INPUT_BYTE` times the size
    of the data.
    """

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.max_bytes_read = MAX_BYTES_READ_PER_INPUT_BYTE * len(data)
        self.bytes_read = 0

    def read(self, size: int | None = -1, /) -> bytes:
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        if self.bytes_read > self.max_bytes_read:
            raise AbiDecodingLimitExceeded(
                f"Read {self.bytes_read} bytes from {len(self.getbuffer())} bytes of data"
            )
        return chunk


class BoundedTupleDecoder(TupleDecoder):
    """
    Tuple decoder that checks pointers only in dynamic tuples.

    A static tuple has no pointers, and validating it decodes it once more at every
    nesting level, so the bytes read would grow with the nesting depth of static
    tuples.
    """

    def validate_pointers(self, stream: ContextFramesBytesIO) -> None:
        if self.is_dynamic:
            super().validate_pointers(stream)


bounded_registry = default_registry.copy()
bounded_registry.unregister_decoder("is_base_tuple")
bounded_registry.register_decoder(
    is_base_tuple, BoundedTupleDecoder, label="is_base_tuple"
)


@functools.lru_cache(maxsize=4096)
def get_bounded_tuple_decoder(types: tuple[TypeStr, ...]) -> BoundedTupleDecoder:
    """
    Get the bounded decoder for the tuple of `types`.

    :param types: ABI types of the values encoded in the data
    :return: Decoder for the tuple of `types`
    """
    return BoundedTupleDecoder(
        decoders=tuple(bounded_registry.get_decoder(type_str) for type_str in types)
    )


def decode_abi_with_read_limit(
    types: Sequence[TypeStr], data: bytes
) -> tuple[Any, ...]:
    """
    Decode `data` like `eth_abi.decode`, with a limit on the bytes read.

    It reads at most `MAX_BYTES_READ_PER_INPUT_BYTE` times the size of `data`.

    :param types: ABI types of the values encoded in `data`
    :param data: ABI encoded values
    :return: Decoded values
    :raises AbiDecodingLimitExceeded: if decoding reads more than the limit
    :raises DecodingError: if `data` is not a valid encoding of `types`
    """
    return get_bounded_tuple_decoder(tuple(types))(ReadLimitedBytesIO(data))
