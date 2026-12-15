"""Таблица ёмкости большой перемены из раздела 4 (шаг 5, «Готово, когда»): python -m preorder.domain.capacity."""

from preorder.domain.capacity import CROISSANT, MORS, SANDWICH, TEA, break_cafes, main, simulate

T_11_30, T_12_10 = 11 * 60 + 30, 12 * 60 + 10


def orders(cafes) -> tuple[int, int, int]:
    return sum(cafe.orders for cafe in cafes), cafes[0].orders, cafes[1].orders


def test_sandwich_and_tea_ordered_during_class():
    cafes = simulate([SANDWICH, TEA], T_11_30, break_cafes())
    assert orders(cafes) == (30, 13, 17)
    assert sum(cafe.six_slots for cafe in cafes) == 4      # сборка окном раньше: ячейка в шести интервалах


def test_share_06_gives_23():
    assert orders(simulate([SANDWICH, TEA], T_11_30, break_cafes(lane_cap=3)))[0] == 23


def test_sandwich_and_tea_ordered_at_break_start():
    assert orders(simulate([SANDWICH, TEA], T_12_10, break_cafes())) == (16, 6, 10)


def test_stock_limited_by_quota_then_counter_then_shelf():
    assert orders(simulate([CROISSANT, MORS], T_11_30, break_cafes(quota=15))) == (30, 15, 15)
    assert orders(simulate([CROISSANT, MORS], T_11_30, break_cafes())) == (72, 36, 36)        # 6 пакетов × 6 × 2
    assert orders(simulate([CROISSANT, MORS], T_11_30, break_cafes(shelf_cells=24)))[0] == 60


def test_script_prints_the_table(capsys):
    main()
    out = capsys.readouterr().out
    for row in ("«Сэндвич и чай», все оформили во время пары, в 11:30            30      13       17",
                "То же при 3 минутах предзаказа на повара (доля 0,6)             23",
                "«Сэндвич и чай», все оформили в начале перемены, в 12:10        16       6       10",
                "«Круассан и морс» с витрины, квота 15 на кафе                   30      15       15",
                "«Круассан и морс» с витрины без квоты                           72"):
        assert row in out
