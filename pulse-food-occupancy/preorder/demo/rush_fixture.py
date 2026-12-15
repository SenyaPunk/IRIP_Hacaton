# app/demo/rush_fixture.py — 20 попыток «Наплыва перед переменой»: порядок, корзины и ожидаемый исход
SW_TEA = [("sandwich-chicken", 1), ("tea-black", 1)]          # сэндвич и чай
BIG = [("sandwich-chicken", 2), ("tea-black", 1)]             # два сэндвича и чай: 8 минут со сборкой
WANTED, ACCEPT_UNTIL = "12:10", "12:20"                        # все просят 12:10 и соглашаются не позже 12:20

#  №  студент    корзина «Только 1-й этаж»  исход      этаж  выдача   номер
RUSH = [
    ( 1, "rush-01", SW_TEA, False, "on_time", -1, "12:10", 201),
    ( 2, "rush-02", SW_TEA, False, "on_time",  1, "12:10", 202),
    ( 3, "rush-03", SW_TEA, False, "on_time", -1, "12:10", 203),
    ( 4, "rush-04", SW_TEA, False, "on_time",  1, "12:10", 204),
    ( 5, "rush-05", SW_TEA, True,  "on_time",  1, "12:10", 205),
    ( 6, "rush-06", SW_TEA, False, "on_time", -1, "12:10", 206),
    ( 7, "rush-07", SW_TEA, False, "on_time", -1, "12:10", 207),
    ( 8, "rush-08", SW_TEA, False, "on_time", -1, "12:10", 208),
    ( 9, "rush-09", SW_TEA, False, "later",   -1, "12:15", 209),
    (10, "rush-10", BIG,    False, "later",    1, "12:15", 210),
    (11, "rush-11", SW_TEA, False, "later",   -1, "12:15", 211),
    (12, "rush-12", SW_TEA, True,  "later",    1, "12:20", 212),
    (13, "rush-13", SW_TEA, False, "later",   -1, "12:20", 213),
    (14, "rush-14", SW_TEA, False, "later",   -1, "12:20", 214),
    (15, "rush-15", SW_TEA, False, "later",    1, "12:20", 215),
    (16, "rush-16", SW_TEA, False, "none",  None, None,    None),
    (17, "rush-17", SW_TEA, False, "none",  None, None,    None),
    (18, "rush-18", SW_TEA, True,  "none",  None, None,    None),
    (19, "rush-19", SW_TEA, False, "none",  None, None,    None),
    (20, "rush-20", SW_TEA, False, "none",  None, None,    None),
]
# итог: 8 — к 12:10, 7 — позже, 5 — без заказа; «Только 1-й этаж» (5, 12, 18) — по одному;
# этаж 1 — 6 заказов (2, 4, 5, 10, 12, 15), этаж −1 — 9
