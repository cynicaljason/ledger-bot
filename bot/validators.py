"""Address and number validation per chain."""
import hashlib
import re
from decimal import Decimal, InvalidOperation

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        i = _B58.find(c)
        if i < 0:
            raise ValueError("invalid base58 character")
        n = n * 58 + i
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    leading_zeros = len(s) - len(s.lstrip("1"))
    return b"\x00" * leading_zeros + body


def valid_evm(addr: str) -> bool:
    return bool(_EVM_RE.match(addr))


def valid_tron(addr: str) -> bool:
    if len(addr) != 34 or not addr.startswith("T"):
        return False
    try:
        raw = b58decode(addr)
    except ValueError:
        return False
    if len(raw) != 25 or raw[0] != 0x41:
        return False
    payload, checksum = raw[:21], raw[21:]
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] == checksum


def valid_solana(addr: str) -> bool:
    if not 32 <= len(addr) <= 44:
        return False
    try:
        return len(b58decode(addr)) == 32
    except ValueError:
        return False


# code -> (display name, validator)
CHAINS = {
    "ETH": ("Ethereum", valid_evm),
    "ARB": ("Arbitrum", valid_evm),
    "TRON": ("Tron", valid_tron),
    "SOL": ("Solana", valid_solana),
}


def valid_address(chain: str, addr: str) -> bool:
    return CHAINS[chain][1](addr.strip())


def parse_positive_decimal(text: str) -> Decimal | None:
    cleaned = text.strip().replace(",", "").replace("₹", "")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value
