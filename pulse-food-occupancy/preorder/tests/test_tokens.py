"""QR-код заказа (шаг 6): формат токена, HMAC кода и ввод сканером в русской раскладке."""

import re

from preorder.domain.tokens import code_hmac, normalize_code, sha256

EN_TO_RU = str.maketrans("QWERTYUIOPASDFGHJKLZXCVBNM", "ЙЦУКЕНГШЩЗФЫВАПРОЛДЯЧСМИТЬ")
TOKEN = "PF1RI7VYGPCPMCNNIODR6PFWIGXUQ"          # пример из плана: PF1 и 26 символов Base32


def test_example_token_format():
    assert re.fullmatch(r"PF1[A-Z2-7]{26}", TOKEN)


def test_russian_layout_scan_normalizes_back():
    scanned = TOKEN.translate(EN_TO_RU)           # сканер-клавиатура в русской раскладке: те же клавиши
    assert scanned != TOKEN and scanned.startswith("ЗА1")
    assert normalize_code(scanned) == TOKEN
    assert normalize_code(f"  {scanned.lower()}\n") == TOKEN    # регистр и пробелы сканера не мешают
    assert normalize_code("407215") == "407215"


def test_code_hmac_depends_on_order_and_secret():
    secret = "code-secret-for-tests-0123456789-abcdef"
    assert code_hmac(secret, 5012, "407215") == code_hmac(secret, 5012, "407215")
    assert code_hmac(secret, 5012, "407215") != code_hmac(secret, 5013, "407215")      # код — только с номером заказа
    assert code_hmac(secret, 5012, "407215") != code_hmac(secret + "x", 5012, "407215")
    assert "407215" not in code_hmac(secret, 5012, "407215")
    assert len(sha256(TOKEN)) == 64
