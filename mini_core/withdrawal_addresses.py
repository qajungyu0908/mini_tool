"""Offline address-format fixtures. No private keys, wallet creation or network calls.

Formats: TRON Base58Check (0x41), EIP-55, Bitcoin P2PKH (0x00),
and XRP Ledger classic account addresses (0x00, XRP alphabet).
"""
from dataclasses import dataclass
import hashlib
import secrets

from PySide6.QtCore import QCryptographicHash

BITCOIN_ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
XRP_ALPHABET = 'rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz'


@dataclass(frozen=True)
class AddressGroup:
    key: str
    label: str


ADDRESS_GROUPS = (
    AddressGroup('tron', 'USDT(TRC) / USDC(TRC) / TRX'),
    AddressGroup('evm', 'USDT(ERC) / USDT(Polygon) / USDT(BEP) / ETH / USDC(ERC) / USDC(Polygon) / XAUT(ERC)'),
    AddressGroup('btc', 'BTC'),
    AddressGroup('xrp', 'Ripple (XRP)'),
)


def base58check(payload: bytes, alphabet: str = BITCOIN_ALPHABET) -> str:
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    raw = payload + checksum
    number = int.from_bytes(raw, 'big')
    encoded = ''
    while number:
        number, digit = divmod(number, 58)
        encoded = alphabet[digit] + encoded
    zeroes = len(raw) - len(raw.lstrip(b'\0'))
    return alphabet[0] * zeroes + encoded


def checksum_evm(address: bytes) -> str:
    if len(address) != 20:
        raise ValueError('EVM 地址必須是 20 bytes。')
    lower = address.hex()
    digest = bytes(QCryptographicHash.hash(lower.encode('ascii'),
                   QCryptographicHash.Algorithm.Keccak_256)).hex()
    return '0x' + ''.join(char.upper() if int(digest[i], 16) >= 8 else char
                          for i, char in enumerate(lower))


def generate_address(group: str) -> str:
    if group not in {entry.key for entry in ADDRESS_GROUPS}:
        raise ValueError('不支援的地址類型。')
    payload = secrets.token_bytes(20)
    if group == 'evm':
        return checksum_evm(payload)
    prefix = b'\x41' if group == 'tron' else b'\0'
    alphabet = XRP_ALPHABET if group == 'xrp' else BITCOIN_ALPHABET
    return base58check(prefix + payload, alphabet)


def generate_addresses() -> dict[str, str]:
    return {group.key: generate_address(group.key) for group in ADDRESS_GROUPS}
