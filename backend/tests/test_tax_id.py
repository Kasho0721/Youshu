"""D25/D28：统一社会信用代码校验位（GB 32100-2015）单元测试。

全部为虚构合成的 17 位前缀 + 计算出的校验位，不代表任何真实企业。
"""

from __future__ import annotations

import pytest

from app.services.tax_id import (
    TAX_ID_ALPHABET,
    normalize_tax_id_for_checksum,
    tax_id_check_digit,
    tax_id_checksum_ok,
)

# 虚构前缀（第 1 位用 1/9 均可，这里不追求行政区划真实）
PREFIXES = (
    "12345678901234567",
    "91310000MA1FL0QH8",
    "91330000MA2ABC123",
)


@pytest.mark.parametrize("prefix", PREFIXES)
def test_check_digit_is_deterministic_and_valid(prefix):
    check = tax_id_check_digit(prefix)
    assert check in TAX_ID_ALPHABET
    value = prefix + check
    assert len(value) == 18
    assert tax_id_checksum_ok(value) is True


@pytest.mark.parametrize("prefix", PREFIXES[:2])
def test_every_single_character_mutation_is_rejected(prefix):
    """D28 §7.10：18 个位置 × 其余 30 个字母表字符全部必须校验失败。"""
    value = prefix + tax_id_check_digit(prefix)
    assert len(TAX_ID_ALPHABET) == 31
    for index in range(18):
        for replacement in TAX_ID_ALPHABET:
            if replacement == value[index]:
                continue
            mutated = value[:index] + replacement + value[index + 1 :]
            assert tax_id_checksum_ok(mutated) is False, (index, replacement, mutated)


def test_non_18_formats_are_skipped():
    assert tax_id_checksum_ok("123456789012345") is True  # 15 位旧税号
    assert tax_id_checksum_ok("91310000MA1FL0QH8") is True  # 17 位不做校验
    assert tax_id_checksum_ok("123456789012345678901") is True  # 21 位不做校验
    assert tax_id_checksum_ok("") is True


def test_spaces_lowercase_and_fullwidth_are_normalized_for_check():
    prefix = PREFIXES[1]
    value = prefix + tax_id_check_digit(prefix)
    assert tax_id_checksum_ok(f" {value.lower()[:8]} {value.lower()[8:]} ") is True
    fullwidth = "".join(
        chr(ord(char) + 0xFEE0) if "0" <= char <= "9" or "A" <= char <= "Z" else char
        for char in value
    )
    assert fullwidth != value
    assert tax_id_checksum_ok(fullwidth) is True
    assert normalize_tax_id_for_checksum(fullwidth) == value


def test_18_chars_outside_alphabet_fail():
    # I / O / S / V / Z 不在 GB32100-2015 字母表中
    value = PREFIXES[1] + tax_id_check_digit(PREFIXES[1])
    for char in "IOSVZ":
        mutated = value[:-1] + char
        assert tax_id_checksum_ok(mutated) is False, char


def test_check_digit_rejects_invalid_prefix():
    with pytest.raises(ValueError):
        tax_id_check_digit("1234567890123456")  # 16 位
    with pytest.raises(ValueError):
        tax_id_check_digit("1234567890123456Z")  # Z 不在字母表
