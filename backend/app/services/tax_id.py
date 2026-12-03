"""统一社会信用代码（18 位）校验位：GB 32100-2015。

- 字母表（31 个字符，剔除易混 I/O/S/V/Z）：
  0123456789ABCDEFGHJKLMNPQRTUWXY
- 前 17 位加权因子（从左到右）：
  1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28
- 校验位计算：sum(第 i 位字符在字母表中的序号 × 权重_i) mod 31，
  映射 c = (31 - sum % 31) % 31，第 18 位应为字母表[c]。

输入先做 NFKC 归一化（全角数字/字母转半角）、去空白并转大写，因此
"９１３１００００ＭＡ１ＦＬ０ＱＨ８９" 与 "91310000MA1FL0QH89" 等价；
校验不改变保存值。15 位旧税号或其他非 18 位格式不做校验（继续由接口层
做格式检查），直接返回 True。
"""

from __future__ import annotations

import re
import unicodedata

TAX_ID_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
TAX_ID_WEIGHTS: tuple[int, ...] = (
    1,
    3,
    9,
    27,
    19,
    26,
    16,
    17,
    20,
    29,
    25,
    13,
    8,
    24,
    10,
    30,
    28,
)
_WHITESPACE = re.compile(r"\s+")


def normalize_tax_id_for_checksum(value: str) -> str:
    """NFKC 归一化（全角→半角）、去空白、转大写；不改变保存值。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return _WHITESPACE.sub("", text).upper()


def tax_id_check_digit(first17: str) -> str:
    """按 GB 32100-2015 计算 17 位前缀的校验位；输入不合法时抛 ValueError。"""
    text = normalize_tax_id_for_checksum(first17)
    if len(text) != 17 or any(char not in TAX_ID_ALPHABET for char in text):
        raise ValueError("需要 17 位、字符均在 GB32100-2015 字母表内的前缀")
    total = sum(
        TAX_ID_ALPHABET.index(char) * weight
        for char, weight in zip(text, TAX_ID_WEIGHTS)
    )
    return TAX_ID_ALPHABET[(31 - total % 31) % 31]


def tax_id_checksum_ok(tax_id: str) -> bool:
    """18 位统一社会信用代码校验位是否正确；非 18 位格式返回 True（不做校验）。"""
    text = normalize_tax_id_for_checksum(tax_id)
    if len(text) != 18:
        return True
    body, check = text[:17], text[17]
    if check not in TAX_ID_ALPHABET or any(
        char not in TAX_ID_ALPHABET for char in body
    ):
        return False
    return tax_id_check_digit(body) == check
