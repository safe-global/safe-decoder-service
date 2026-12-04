# SPDX-License-Identifier: FSL-1.1-MIT
import unittest
from typing import Any
from unittest.mock import patch

from eth_abi import decode, encode
from eth_abi.exceptions import InsufficientDataBytes, InvalidPointer

from ...services import abi_decoding
from ...services.abi_decoding import (
    AbiDecodingLimitExceeded,
    ReadLimitedBytesIO,
    decode_abi_with_read_limit,
)

ADDRESS = "0x" + "11" * 20


def nest_in_tuples(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = (value,)
    return value


# Types and values whose encoding needs every kind of decoder: static and dynamic
# tuples, sized and dynamic arrays, nested containers and empty values
CANONICAL_ENCODINGS: list[tuple[list[str], list[Any]]] = [
    ([], []),
    (["address", "uint256"], [ADDRESS, 1]),
    (["bytes", "string"], [b"\x01" * 33, "safe"]),
    (["bytes[]"], [[b"", b"\x02" * 100, b"\x03"]]),
    (["string[]"], [[""] * 50]),
    (["uint256[][]"], [[[1, 2, 3], [], [4]]]),
    (["uint256[][][][]"], [[[[[1], []], [[2, 3]]], []]]),
    (["uint256[3][]"], [[[1, 2, 3], [4, 5, 6]]]),
    (["(uint256,string)[3][]"], [[[(1, ""), (2, "a"), (3, "")]] * 4]),
    (["string[3]", "uint8"], [["", "a", ""], 7]),
    (["(address,uint256,bytes)[]"], [[(ADDRESS, 5, b"\x02" * 100)] * 20]),
    (["((uint256,uint256)[2],string)[]"], [[(((1, 2), (3, 4)), "")] * 10]),
    (["(((string)))[]"], [[((("",),),)] * 30]),
    (
        ["(uint8,bool,address,bytes32,int128)[]"],
        [[(1, True, ADDRESS, b"\x03" * 32, -5)]],
    ),
    (["((uint256,(address,bool)),bytes)"], [((1, (ADDRESS, False)), b"\x04")]),
    (["(" * 12 + "uint256" + ")" * 12], [nest_in_tuples(7, 12)]),
    (["(" * 12 + "uint256" + ")" * 12, "bytes"], [nest_in_tuples(7, 12), b""]),
    # Static words of a dynamic tuple are read twice: the closest case to the limit
    (["uint256"] * 100 + ["string"], [1] * 100 + [""]),
]


class TestReadLimitedBytesIO(unittest.TestCase):
    def test_read_limit(self):
        """
        Reads count every byte returned, also after seeking back.

        Reading fails once they pass twice the size of the data.
        """
        stream = ReadLimitedBytesIO(b"\x00" * 64)
        self.assertEqual(len(stream.read(64)), 64)
        stream.seek(0)
        self.assertEqual(len(stream.read()), 64)
        self.assertEqual(stream.bytes_read, 128)
        # Reading past the end returns nothing and costs nothing
        self.assertEqual(stream.read(32), b"")

        stream.seek(63)
        with self.assertRaises(AbiDecodingLimitExceeded):
            stream.read(1)


class TestDecodeAbiWithReadLimit(unittest.TestCase):
    def test_decodes_canonical_encodings_like_eth_abi(self):
        """
        Every canonical encoding decodes to the same values as `eth_abi.decode`.

        Decoding stays inside the read limit.
        """
        for types, values in CANONICAL_ENCODINGS:
            with self.subTest(types=types):
                encoded = encode(types, values)
                self.assertEqual(
                    decode_abi_with_read_limit(types, encoded), decode(types, encoded)
                )

    def test_raises_when_reads_exceed_the_limit(self):
        """
        An array of strings goes over a limit of one byte read per input byte.

        Pointers are read twice.
        """
        encoded = encode(["string[]"], [["a", "b"]])
        with (
            patch.object(abi_decoding, "MAX_BYTES_READ_PER_INPUT_BYTE", 1),
            self.assertRaises(AbiDecodingLimitExceeded),
        ):
            decode_abi_with_read_limit(["string[]"], encoded)

    def test_static_tuples_are_read_once(self):
        """
        Calls with only static arguments read each byte once.

        Nested static tuples are included, so they fit a limit of one byte read per
        input byte.
        """
        for types, values in (
            (["(" * 20 + "uint256" + ")" * 20], [nest_in_tuples(7, 20)]),
            (
                ["((uint256,(address,bool)[2]),uint256)", "uint8"],
                [((1, ((ADDRESS, True), (ADDRESS, False))), 2), 3],
            ),
        ):
            with self.subTest(types=types):
                encoded = encode(types, values)
                with patch.object(abi_decoding, "MAX_BYTES_READ_PER_INPUT_BYTE", 1):
                    self.assertEqual(
                        decode_abi_with_read_limit(types, encoded),
                        decode(types, encoded),
                    )

    def test_keeps_the_eth_abi_checks(self):
        """
        Pointers into the head or past the data and truncated data are rejected.

        `eth_abi.decode` rejects them too.
        """
        encoded = encode(["uint256", "bytes"], [1, b"\x01"])
        pointer_into_head = encoded[:32] + (32).to_bytes(32, "big") + encoded[64:]
        pointer_past_data = encoded[:32] + (1024).to_bytes(32, "big") + encoded[64:]
        for invalid_encoding in (pointer_into_head, pointer_past_data):
            with self.assertRaises(InvalidPointer):
                decode_abi_with_read_limit(["uint256", "bytes"], invalid_encoding)

        with self.assertRaises(InsufficientDataBytes):
            decode_abi_with_read_limit(["(uint256,uint256)"], encoded[:48])
