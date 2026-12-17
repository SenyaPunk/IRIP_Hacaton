"""Тестовые кафе, график, меню и роли в отдельной БД каждого корпуса."""

import argparse
from datetime import time

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.config import get_settings
from preorder.db import make_engine

# Точки питания корпуса: id, название, подпись. Точку выбирает студент; у точки одна или несколько стоек.
POINTS = {
    "v78": [
        ("unik", "Юник", "1 и -1 этаж / общее меню"),
        ("panda", "Панадас-кафе", "Азиатская кухня / 1 этаж"),
        ("canteen", "Столовая", "Обеды и выпечка / -1 этаж"),
        ("korpus-b", "Столовая (корпус Б)", "Обеды и кофе / 1 этаж"),
    ],
    "s20": [("s20", "Кафе С-20", "1 и -1 этаж")],
    "mp1": [("mp1", "Буфет МП-1", "1 этаж")],
}
# Кафе (стойка с кухней): id, точка, название, этаж, стойка, код зала, поваров на смене,
# название точки в модуле загруженности. Этаж стойки выдачи может отличаться от этажа зала.
CAFES = {
    "v78": [
        ("floor-1", "unik", "Юник (1 этаж)", 1, "А", "cafe-1", 2, "Юник (1 этаж)"),
        ("floor-minus-1", "unik", "Юник (-1 этаж)", -1, "Б", "cafe-minus-1", 3, "Юник (-1 этаж)"),
        ("panda", "panda", "Панадас-кафе", 1, "В", "panda", 2, "Панадас-кафе"),
        ("canteen", "canteen", "Столовая", -1, "Г", "canteen", 4, "Столовая"),
        ("korpus-b", "korpus-b", "Столовая (корпус Б)", 1, "Д", "korpus-b", 3, "Столовая (корпус Б)"),
    ],
    "s20": [
        ("floor-1", "s20", "Кофейня у ауд. 204", 1, "А", "cafe-1", 2, "Кофейня у ауд. 204 (новая)"),
        ("floor-minus-1", "s20", "Столовая корпуса С-20", -1, "Б", "cafe-minus-1", 3, "Столовая корпуса С-20"),
    ],
    "mp1": [("floor-1", "mp1", "Буфет МП-1", 1, "А", "cafe-1", 2, "Буфет МП-1")],
}
# Кафе корпуса -> точка в модуле загруженности (свежие замеры зала нужны варианту «В зале»).
CAMPUS_CANTEENS = {campus: {cafe[0]: cafe[7] for cafe in cafes} for campus, cafes in CAFES.items()}
OPENS, CLOSES = time(8, 0), time(18, 0)     # без выходных: демо и репетиции идут в любой день

# пары по шаблону расписания РТУ МИРЭА; большая перемена 12:10-12:40
BELLS = [
    (1, time(9, 0), time(10, 30)),
    (2, time(10, 40), time(12, 10)),
    (3, time(12, 40), time(14, 10)),
    (4, time(14, 20), time(15, 50)),
    (5, time(16, 20), time(17, 50)),
    (6, time(18, 0), time(19, 30)),
]

BOTH = ("floor-1", "floor-minus-1")
MINUS_1 = ("floor-minus-1",)
UNIK = BOTH                                 # у двух залов Юника одно меню
PANDA = ("panda",)
CANTEEN = ("canteen",)
KORPUS_B = ("korpus-b",)

# id, название, кафе, цена ₽, вид, минут работы, минут до готовности, допустимое ожидание, квота витрины,
# халяль подтверждён, аллергены (docs/decisions.md, решение 19), категория, описание
DISHES = [
    ("sandwich-chicken", "Сэндвич с курицей", BOTH, 260, "cook", 3, 3, 30, None, True, ["gluten"], "snack",
     "Курица гриль, томаты, салат, соус на хлебе чиабатта"),
    ("tea-black", "Чай", BOTH, 60, "cook", 1, 1, 15, None, False, [], "drink", "Чёрный чай, 300 мл"),
    ("omelet", "Омлет в духовке", BOTH, 190, "cook", 2, 8, 10, None, False, ["eggs", "milk"], "hot",
     "Пышный омлет с зеленью"),
    ("soup-day", "Суп дня", MINUS_1, 180, "cook", 2, 6, 15, None, False, ["celery"], "soup",
     "Куриный суп с лапшой и овощами"),
    ("pizza", "Пицца", MINUS_1, 290, "cook", 1, 11, 10, None, False, ["gluten", "milk"], "hot",
     "Пепперони, моцарелла, томатный соус"),
    ("plov", "Плов", MINUS_1, 240, "cook", 6, 6, 20, None, True, [], "hot", "Рис, говядина, морковь, специи"),
    ("croissant", "Круассан", BOTH, 90, "stock", 0, 0, 60, 15, False, ["gluten", "milk", "eggs"], "snack",
     "Сливочный круассан"),
    ("mors", "Морс", BOTH, 70, "stock", 0, 0, 60, 15, False, [], "drink", "Клюквенный морс, 300 мл"),
]

COFFEE_SHOP = [
    ("coffee", "Капучино", ("floor-1",), 140, "cook", 2, 2, 10, None, False, ["milk"], "drink", "Капучино, 300 мл"),
    ("apple-puff", "Слойка с яблоком", ("floor-1",), 110, "stock", 0, 0, 60, 20, False, ["gluten", "eggs", "milk"],
     "snack", "Слоёное тесто, печёные яблоки"),
]

# Фото блюд В-78 лежат в app/static/menu: путь сохраняется в dishes.photo_url.
PHOTOS: dict[str, str] = {}


def cook(work: int, lead: int, hold: int = 10) -> tuple:
    return "cook", work, lead, hold, None


def stock(quota: int, hold: int = 120) -> tuple:
    return "stock", 0, 0, hold, quota


def dish(dish_id: str, name: str, cafes: tuple, price: int, kitchen: tuple, category: str, photo: str,
         allergens: tuple = (), description: str | None = None, halal: bool = False) -> tuple:
    PHOTOS[dish_id] = f"/static/menu/{photo}.jpg"
    return (dish_id, name, cafes, price, *kitchen, halal, list(allergens), category, description)


# Цены с копейками округлены до рубля: деньги в заказах, оплатах и возвратах хранятся в целых рублях.
G, E, M, F, S, SE, N, C = "gluten", "eggs", "milk", "fish", "soy", "sesame", "nuts", "celery"
COFFEE, TEA, BAKED = cook(2, 2), cook(1, 1, 15), stock(20)
GRILL, FRYER, WOK, PIZZA, SWEET = cook(3, 6), cook(1, 5), cook(4, 6), cook(1, 8), stock(10)

# Unifood: одно меню в обоих залах Юника, заказы делятся между залами по загрузке.
# Сэндвич с курицей и чай сохранили id: на них построен «Наплыв перед переменой».
UNIFOOD_MENU = [
    dish("uf-americano-200", "Американо, 200 мл", UNIK, 141, COFFEE, "drink", "unifood/americano-200",
         description="Чёрный кофе"),
    dish("uf-americano-400", "Американо, 400 мл", UNIK, 171, COFFEE, "drink", "unifood/americano-400",
         description="Чёрный кофе"),
    dish("uf-cappuccino-200", "Капучино, 200 мл", UNIK, 146, COFFEE, "drink", "unifood/cappuccino-200", (M,),
         "Эспрессо и молочная пена"),
    dish("uf-cappuccino-400", "Капучино, 400 мл", UNIK, 196, COFFEE, "drink", "unifood/cappuccino-400", (M,),
         "Эспрессо и молочная пена"),
    dish("uf-latte-200", "Латте, 200 мл", UNIK, 146, COFFEE, "drink", "unifood/latte-200", (M,),
         "Эспрессо и горячее молоко"),
    dish("uf-latte-400", "Латте, 400 мл", UNIK, 196, COFFEE, "drink", "unifood/latte-400", (M,),
         "Эспрессо и горячее молоко"),
    dish("uf-espresso", "Эспрессо, 45 мл", UNIK, 106, cook(1, 1), "drink", "unifood/espresso-45"),
    dish("uf-espresso-double", "Двойной эспрессо, 90 мл", UNIK, 146, cook(1, 1), "drink",
         "unifood/espresso-double-90"),
    dish("tea-black", "Чай, 200 мл", UNIK, 46, TEA, "drink", "unifood/tea-200", description="Чёрный чай"),
    dish("uf-tea-400", "Чай, 400 мл", UNIK, 66, TEA, "drink", "unifood/tea-400", description="Чёрный чай"),

    dish("uf-burger-beef", "Бургер с говядиной", UNIK, 265, GRILL, "hot", "unifood/beef-burger", (G, M, SE),
         "250 г / говяжья котлета, сыр, овощи, соус"),
    dish("uf-burger-chicken", "Бургер куриный", UNIK, 219, GRILL, "hot", "unifood/chicken-burger", (G, E, SE),
         "250 г / куриная котлета, салат, томаты, соус", halal=True),
    dish("uf-hotdog", "Хот-дог куриный", UNIK, 184, cook(2, 3), "hot", "unifood/chicken-hotdog", (G,),
         "200 г / куриная сосиска, булочка, соусы"),
    dish("uf-burrito", "Буррито с говядиной", UNIK, 201, cook(2, 4), "hot", "unifood/beef-burrito", (G, M),
         "180 г / говядина, фасоль, рис, сыр в тортилье"),
    dish("uf-shawarma", "Шаурма с курицей", UNIK, 230, cook(4, 5), "hot", "unifood/chicken-shawarma", (G, E),
         "380 г / курица, овощи, соус в лаваше", halal=True),
    dish("uf-sandwich-salmon", "Сэндвич с сёмгой", UNIK, 288, stock(12), "snack", "unifood/salmon-sandwich",
         (G, F, M), "210 г / слабосолёная сёмга, сливочный сыр, огурец"),
    dish("sandwich-chicken", "Сэндвич с курицей", UNIK, 184, cook(3, 3, 30), "snack", "unifood/chicken-sandwich",
         (G,), "200 г / курица гриль, томаты, салат, соус", halal=True),
    dish("uf-sandwich-ham", "Сэндвич с ветчиной", UNIK, 173, stock(15), "snack", "unifood/ham-sandwich", (G, M),
         "180 г / ветчина, сыр, салат"),

    dish("uf-fries", "Картофель фри", UNIK, 92, FRYER, "snack", "unifood/fries", description="110 г"),
    dish("uf-wedges", "Картофель по-деревенски", UNIK, 92, FRYER, "snack", "unifood/potato-wedges",
         description="110 г"),
    dish("uf-cheese-sticks", "Сырные палочки", UNIK, 127, FRYER, "snack", "unifood/cheese-sticks", (G, E, M),
         "110 г"),
    dish("uf-nuggets", "Наггетсы куриные", UNIK, 127, FRYER, "snack", "unifood/chicken-nuggets", (G, E), "110 г"),
    dish("uf-sweet-potato", "Батат сладкий", UNIK, 166, FRYER, "snack", "unifood/sweet-potato",
         description="110 г"),
    dish("uf-chicken-bites", "Байтсы куриные", UNIK, 151, FRYER, "snack", "unifood/chicken-bites", (G,), "110 г"),
    dish("uf-caesar", "Цезарь с курицей", UNIK, 311, stock(15), "salad", "unifood/chicken-caesar", (G, E, M, F),
         "Курица, салат романо, сухарики, пармезан, соус цезарь"),
    dish("uf-french-salad", "Французский салат с курицей", UNIK, 201, stock(15), "salad",
         "unifood/french-chicken-salad", (E, M), "Курица, овощи, сыр, соус"),
    dish("uf-mushroom-soup", "Крем-суп грибной", UNIK, 136, cook(1, 3, 15), "soup", "unifood/mushroom-soup", (M,),
         "310 г / шампиньоны, сливки"),

    dish("uf-rice-chicken", "Рис с курицей", UNIK, 287, WOK, "hot", "unifood/rice-chicken", (E, S),
         "280 г / вок: рис, курица, овощи, соевый соус"),
    dish("uf-rice-shrimp", "Рис с креветками", UNIK, 334, WOK, "hot", "unifood/rice-shrimp", (E, S),
         "260 г / вок: рис, креветки, овощи, соевый соус"),
    dish("uf-noodles-chicken", "Лапша с курицей", UNIK, 287, WOK, "hot", "unifood/noodles-chicken", (G, E, S),
         "280 г / вок: лапша, курица, овощи"),
    dish("uf-noodles-shrimp", "Лапша с креветками", UNIK, 334, WOK, "hot", "unifood/noodles-shrimp", (G, E, S),
         "260 г / вок: лапша, креветки, овощи"),
    dish("uf-noodles-veg", "Вегетарианская лапша", UNIK, 253, WOK, "hot", "unifood/noodles-vegetarian", (G, S),
         "210 г / вок: лапша, овощи", halal=True),
    dish("uf-pizza-bbq", "Пицца «Барбекю»", UNIK, 104, PIZZA, "hot", "unifood/pizza-bbq", (G, M),
         "110 г / кусок пиццы"),
    dish("uf-pizza-caesar", "Пицца «Цезарь»", UNIK, 104, PIZZA, "hot", "unifood/pizza-caesar", (G, E, M, F),
         "110 г / кусок пиццы"),
    dish("uf-pizza-pepperoni", "Пицца «Пепперони»", UNIK, 104, PIZZA, "hot", "unifood/pizza-pepperoni", (G, M),
         "110 г / кусок пиццы"),
    dish("uf-pizza-ham-mushroom", "Пицца «Ветчина и грибы»", UNIK, 104, PIZZA, "hot",
         "unifood/pizza-ham-mushroom", (G, M), "110 г / кусок пиццы"),
    dish("uf-pizza-four-cheese", "Пицца «4 сыра»", UNIK, 104, PIZZA, "hot", "unifood/pizza-four-cheese", (G, M),
         "110 г / кусок пиццы"),
    dish("uf-pizza-margherita", "Пицца «Маргарита»", UNIK, 104, PIZZA, "hot", "unifood/pizza-margherita", (G, M),
         "110 г / кусок пиццы"),
    dish("uf-pizza-meat", "Пицца «Мясная»", UNIK, 104, PIZZA, "hot", "unifood/pizza-meat", (G, M),
         "110 г / кусок пиццы"),

    dish("uf-pie-cabbage-egg", "Пирожок с капустой и яйцом", UNIK, 61, BAKED, "snack", "unifood/pie-cabbage-egg",
         (G, E), "Выпечка"),
    dish("uf-pie-chicken-cheese", "Пирожок с курицей и сыром", UNIK, 101, BAKED, "snack",
         "unifood/pie-chicken-cheese", (G, E, M), "Выпечка"),
    dish("uf-pie-jam", "Пирожок с повидлом", UNIK, 76, BAKED, "snack", "unifood/pie-jam", (G, E), "Выпечка"),
    dish("uf-pie-berry", "Пирожок с ягодой", UNIK, 91, BAKED, "snack", "unifood/pie-berry", (G, E), "Выпечка"),
    dish("uf-pie-scallion-egg", "Пирожок с луком и яйцом", UNIK, 61, BAKED, "snack", "unifood/pie-scallion-egg",
         (G, E), "Выпечка"),
    dish("uf-pie-meat", "Пирожок с мясом", UNIK, 121, BAKED, "snack", "unifood/pie-meat", (G, E), "Выпечка"),
    dish("uf-sausage-roll", "Сосиска в тесте", UNIK, 121, BAKED, "snack", "unifood/sausage-roll", (G, E, M),
         "Выпечка"),
    dish("uf-curd-raisin-bun", "Булочка с творогом / изюмом", UNIK, 76, BAKED, "snack", "unifood/curd-raisin-bun",
         (G, E, M), "Выпечка"),
    dish("uf-poppy-bun", "Булочка с маком", UNIK, 81, BAKED, "snack", "unifood/poppy-bun", (G, E, M), "Выпечка"),
    dish("uf-vatrushka", "Ватрушка с творогом", UNIK, 81, BAKED, "snack", "unifood/vatrushka", (G, E, M),
         "Выпечка"),
    dish("uf-cheese-bun", "Плюшка с сыром", UNIK, 91, BAKED, "snack", "unifood/cheese-bun", (G, E, M), "Выпечка"),
    dish("uf-pie-ham-cheese", "Пирожок с ветчиной и сыром", UNIK, 101, BAKED, "snack", "unifood/pie-ham-cheese",
         (G, E, M), "Выпечка"),

    dish("uf-brownie", "Брауни", UNIK, 241, SWEET, "dessert", "unifood/brownie", (G, E, M, N)),
    dish("uf-sacher", "Захер", UNIK, 221, SWEET, "dessert", "unifood/sacher", (G, E, M)),
    dish("uf-raspberry-pistachio", "Малина-фисташка", UNIK, 301, SWEET, "dessert", "unifood/raspberry-pistachio",
         (G, E, M, N)),
    dish("uf-peanut-crunch", "Арахисовый кранч", UNIK, 271, SWEET, "dessert", "unifood/peanut-crunch",
         (G, E, M, N)),
    dish("uf-tiramisu", "Тирамису", UNIK, 211, SWEET, "dessert", "unifood/tiramisu", (G, E, M)),
    dish("uf-mars", "Марс", UNIK, 221, SWEET, "dessert", "unifood/mars-cake", (G, E, M)),
    dish("uf-cheesecake-ny", "Чизкейк «Нью-Йорк»", UNIK, 144, SWEET, "dessert", "unifood/new-york-cheesecake",
         (G, E, M)),
    dish("uf-cheesecake-mango", "Чизкейк манго", UNIK, 196, SWEET, "dessert", "unifood/mango-cheesecake",
         (G, E, M)),
    dish("uf-medovik", "Медовик", UNIK, 115, SWEET, "dessert", "unifood/medovik", (G, E, M)),
    dish("uf-napoleon", "Наполеон", UNIK, 115, SWEET, "dessert", "unifood/napoleon", (G, E, M)),
    dish("uf-almond-cake", "Миндальный торт", UNIK, 221, SWEET, "dessert", "unifood/almond-cake", (G, E, M, N)),
    dish("uf-three-chocolates", "Три шоколада", UNIK, 184, SWEET, "dessert", "unifood/three-chocolates",
         (G, E, M)),
    dish("uf-prague", "Прага", UNIK, 116, SWEET, "dessert", "unifood/prague-cake", (G, E, M)),
    dish("uf-red-velvet", "Красный бархат", UNIK, 151, SWEET, "dessert", "unifood/red-velvet", (G, E, M)),
    dish("uf-curd-ring", "Творожное кольцо", UNIK, 70, SWEET, "dessert", "unifood/curd-ring", (G, E, M)),
    dish("uf-sochnik", "Сочник", UNIK, 64, SWEET, "dessert", "unifood/sochnik", (G, E, M)),
    dish("uf-kartoshka", "Картошка", UNIK, 101, SWEET, "dessert", "unifood/kartoshka", (G, M)),
    dish("uf-poloska", "Полоска", UNIK, 81, SWEET, "dessert", "unifood/poloska", (G, E, M)),
    dish("uf-carrot-cake", "Морковный кекс", UNIK, 104, SWEET, "dessert", "unifood/carrot-cake", (G, E, M, N)),
    dish("uf-panna-cotta", "Панна-котта", UNIK, 161, SWEET, "dessert", "unifood/panna-cotta", (M,)),

    dish("uf-combo-1", "Комбо 1", UNIK, 288, GRILL, "hot", "unifood/combo-1", (G,),
         "Хот-дог с курицей, картофель фри или по-деревенски, чай или морс"),
    dish("uf-combo-2", "Комбо 2", UNIK, 288, GRILL, "hot", "unifood/combo-2", (G, M),
         "Сэндвич с курицей или ветчиной, картофель фри или по-деревенски, чай или морс"),
    dish("uf-combo-3", "Комбо 3", UNIK, 288, GRILL, "hot", "unifood/combo-3", (G, E, M),
         "Пицца, наггетсы, чай или морс"),
]

# Пандас-кафе: азиатская кухня, своё меню. Выход и цена - из меню кафе.
ASIAN_SALAD, ASIAN_SOUP = stock(15), cook(2, 6)
PANDA_MENU = [
    dish("pd-smashed-cucumbers", "Битые огурцы", PANDA, 226, ASIAN_SALAD, "salad", "pandas/smashed-cucumbers",
         (S, SE), "160 г / огурцы, чеснок, соевая заправка", halal=True),
    dish("pd-asparagus-salad", "Салат из спаржи", PANDA, 226, ASIAN_SALAD, "salad", "pandas/asparagus-salad",
         (S, SE), "160 г / соевая спаржа, морковь, кунжут", halal=True),
    dish("pd-wood-ear-salad", "Салат из древесных грибов муэр", PANDA, 226, ASIAN_SALAD, "salad",
         "pandas/wood-ear-salad", (S, SE), "160 г / грибы муэр, чеснок, кинза", halal=True),
    dish("pd-chuka", "Чука с ореховым соусом", PANDA, 226, ASIAN_SALAD, "salad", "pandas/chuka-salad",
         (S, SE, N), "210 г / водоросли чука, ореховый соус"),
    dish("pd-eggplant-tomato", "Баклажаны жареные с томатом", PANDA, 251, ASIAN_SALAD, "salad",
         "pandas/eggplant-tomato", (S,), "160 г"),
    dish("pd-kimchi", "Кимчи (остро)", PANDA, 226, ASIAN_SALAD, "salad", "pandas/kimchi-salad", (F,),
         "160 г / квашеная пекинская капуста, перец"),

    dish("pd-tom-yum-seafood", "Том-ям с морепродуктами", PANDA, 376, ASIAN_SOUP, "soup", "pandas/tom-yum-seafood",
         (F,), "460 г / креветки, кальмар, грибы, кокосовое молоко"),
    dish("pd-tom-yum-chicken", "Том-ям с курицей", PANDA, 351, ASIAN_SOUP, "soup", "pandas/tom-yum-chicken",
         (F,), "460 г / курица, грибы, кокосовое молоко"),
    dish("pd-tom-yum-ramen", "Том-ям рамен с морепродуктами", PANDA, 501, ASIAN_SOUP, "soup",
         "pandas/tom-yum-ramen-seafood", (G, F), "460 г / лапша рамен, креветки, кальмар"),
    dish("pd-ramen-chicken", "Рамен с курицей", PANDA, 351, ASIAN_SOUP, "soup", "pandas/ramen-chicken", (G, E, S),
         "460 г / лапша, курица, яйцо, зелёный лук"),
    dish("pd-ramen-cheese", "Рамен сырный", PANDA, 426, ASIAN_SOUP, "soup", "pandas/ramen-cheese", (G, E, M, S),
         "460 г / лапша, сырный бульон, яйцо"),
    dish("pd-ramen-kimchi", "Рамен кимчи (остро)", PANDA, 401, ASIAN_SOUP, "soup", "pandas/ramen-kimchi",
         (G, S, F), "460 г / лапша, кимчи, острый бульон"),
    dish("pd-meatball-soup", "Суп с фрикадельками", PANDA, 401, ASIAN_SOUP, "soup", "pandas/meatball-soup",
         (G, C), "460 г"),
    dish("pd-beef-noodle-soup", "Суп с говядиной и лапшой", PANDA, 451, ASIAN_SOUP, "soup",
         "pandas/beef-noodle-soup", (G, S, C), "460 г"),
    dish("pd-kimchi-jjigae", "Кимчи тиге (остро)", PANDA, 501, ASIAN_SOUP, "soup", "pandas/kimchi-jjigae",
         (S, F), "460 г / кимчи, тофу, свинина, острый бульон"),

    dish("pd-funchoza-chicken", "Вок фунчоза с курицей", PANDA, 351, WOK, "hot", "pandas/glass-noodles-chicken",
         (S,), "360 г"),
    dish("pd-funchoza-shrimp", "Вок фунчоза с креветками", PANDA, 376, WOK, "hot", "pandas/glass-noodles-shrimp",
         (S,), "360 г"),
    dish("pd-udon-chicken", "Лапша удон с курицей", PANDA, 351, WOK, "hot", "pandas/udon-chicken", (G, S),
         "360 г"),
    dish("pd-udon-shrimp", "Лапша удон с креветками", PANDA, 376, WOK, "hot", "pandas/udon-shrimp", (G, S),
         "360 г"),
    dish("pd-fried-rice-shrimp", "Жареный рис с креветками", PANDA, 376, WOK, "hot", "pandas/fried-rice-shrimp",
         (E, S), "360 г"),
    dish("pd-fried-rice-chicken", "Жареный рис с курицей", PANDA, 351, WOK, "hot", "pandas/fried-rice-chicken",
         (E, S), "360 г", halal=True),
    dish("pd-fried-rice-beef", "Жареный рис с говядиной", PANDA, 376, WOK, "hot", "pandas/fried-rice-beef",
         (E, S), "360 г"),
    dish("pd-tofu-rice", "Жареный соевый сыр тофу с рисом и овощами", PANDA, 351, WOK, "hot",
         "pandas/tofu-rice-veg", (S,), "410 г", halal=True),
    dish("pd-sweet-sour-shrimp", "Креветки в кисло-сладком соусе с ананасами", PANDA, 501, WOK, "hot",
         "pandas/sweet-sour-shrimp", (G, S), "410 г"),
    dish("pd-chicken-katsu", "Курица кацу в соусе терияки с рисом", PANDA, 401, WOK, "hot", "pandas/chicken-katsu",
         (G, E, S, SE), "460 г"),
    dish("pd-asian-chicken", "Курица по-азиатски с рисом", PANDA, 451, WOK, "hot", "pandas/asian-chicken-rice",
         (S, SE), "410 г"),
    dish("pd-sweet-sour-chicken", "Курица в кисло-сладком соусе с рисом", PANDA, 451, WOK, "hot",
         "pandas/sweet-sour-chicken", (G, S), "410 г"),
    dish("pd-sichuan-beef", "Говядина по-сычуански с рисом", PANDA, 476, WOK, "hot", "pandas/sichuan-beef",
         (S, SE), "460 г"),
]


def canteen_menu(prefix: str, cafes: tuple) -> list[tuple]:
    """Меню столовой. У двух столовых оно одинаковое, но позиции свои: цены, наличие и фото у каждой отдельно."""
    soup, hot, salad = cook(1, 3, 15), cook(2, 5, 15), stock(25)
    items = [
        ("borscht", "Борщ со сметаной", 129, soup, "soup", (M, C), "250 г / свёкла, капуста, говядина, сметана"),
        ("chicken-noodle", "Куриный суп с лапшой", 109, soup, "soup", (G, E, C), "250 г / курица, лапша, морковь"),
        ("solyanka", "Солянка мясная", 159, soup, "soup", (C,), "250 г / копчёности, оливки, лимон"),
        ("cutlet-mash", "Котлета с картофельным пюре", 219, hot, "hot", (G, E, M),
         "270 г / котлета из говядины, пюре на молоке"),
        ("buckwheat-beef", "Гречка с тушёной говядиной", 199, hot, "hot", (), "250 г / гречка, говядина, лук"),
        ("chicken-rice", "Куриная грудка с рисом и овощами", 239, hot, "hot", (), "280 г / филе гриль, рис, брокколи"),
        ("pasta-navy", "Макароны по-флотски", 169, hot, "hot", (G,), "250 г / макароны, говяжий фарш, лук"),
        ("syrniki", "Сырники со сметаной", 159, cook(3, 8), "hot", (G, E, M), "3 шт. / сметана"),
        ("vinegret", "Винегрет", 79, salad, "salad", (), "150 г / свёкла, картофель, морковь, капуста"),
        ("olivier", "Оливье", 99, salad, "salad", (E,), "150 г / картофель, курица, огурец, горошек"),
        ("fresh-salad", "Салат из свежих овощей", 89, salad, "salad", (), "150 г / огурцы, томаты, зелень, масло"),
        ("zapekanka", "Творожная запеканка", 109, stock(15), "dessert", (G, E, M), "150 г / со сметаной"),
        ("kompot", "Компот из сухофруктов", 49, stock(40), "drink", (), "200 мл"),
        ("mors", "Морс клюквенный", 59, stock(40), "drink", (), "200 мл"),
        ("tea-lemon", "Чай с лимоном", 39, TEA, "drink", (), "200 мл"),
    ]
    halal = {"chicken-noodle", "buckwheat-beef", "chicken-rice", "vinegret", "fresh-salad", "kompot", "mors"}
    return [dish(f"{prefix}-{slug}", name, cafes, price, kitchen, category, f"canteen/{slug}", allergens,
                 description, slug in halal)
            for slug, name, price, kitchen, category, allergens, description in items]


CANTEEN_MENU = canteen_menu("st", CANTEEN)            # Столовая, -1 этаж
KORPUS_B_MENU = canteen_menu("stb", KORPUS_B)         # Столовая корпуса Б: то же меню, но отдельная точка

# Прежние позиции В-78 снимаем с продажи. Администратор сможет вернуть их вместе со своими правками.
OLD_V78_MENU = {
    "omelet", "soup-day", "pizza", "plov", "croissant", "mors",
    "panda-wok", "panda-rice", "panda-gyoza", "panda-ramen", "panda-rolls", "panda-mochi", "panda-bubble-tea",
    "panda-green-tea",
    "canteen-borscht", "canteen-noodle", "canteen-cutlet", "canteen-buckwheat", "canteen-syrniki", "canteen-olivier",
    "canteen-vinegret", "canteen-pie", "canteen-kompot", "canteen-tea",
    "kb-pasta", "kb-chicken-rice", "kb-solyanka", "kb-caesar", "kb-sandwich", "kb-croissant", "kb-cheesecake",
    "kb-americano", "kb-mors", "kb-tea",
}
# Сэндвич с курицей и чай остались, но с новыми ценами, названием и описанием: так они выглядели в прежнем меню.
OLD_V78_KEPT = {
    "sandwich-chicken": ("Сэндвич с курицей", "Курица гриль, томаты, салат, соус на хлебе чиабатта", 260),
    "tea-black": ("Чай", "Чёрный чай, 300 мл", 60),
}


def campus_menu(campus_id: str):
    if campus_id == "v78":
        yield from UNIFOOD_MENU
        yield from PANDA_MENU
        yield from CANTEEN_MENU
        yield from KORPUS_B_MENU
        return
    for dish_id, name, cafes, *details in DISHES:
        if dish_id == "pizza" or (campus_id == "mp1" and dish_id == "plov"):
            continue
        yield dish_id, name, ("floor-1",) if campus_id == "mp1" else cafes, *details
    yield from COFFEE_SHOP


# тестовые аккаунты из раздела 14 и сотрудники новых точек В-78: имя для входа, роль, кафе, «Только 1-й этаж», подпись на экране входа
ACCOUNTS = [
    ("student-1", "student", None, False, "Студент"),
    ("student-2", "student", None, True, "Студент (только 1-й этаж)"),
    ("cook-floor-1", "cook", "floor-1", False, "Повар этажа 1"),
    ("cashier-floor-1", "cashier", "floor-1", False, "Кассир этажа 1"),
    ("cook-floor-minus-1", "cook", "floor-minus-1", False, "Повар этажа -1"),
    ("cashier-floor-minus-1", "cashier", "floor-minus-1", False, "Кассир этажа -1"),
    ("admin-floor-1", "cafe_admin", "floor-1", False, "Администратор кафе этажа 1"),
    ("admin-floor-minus-1", "cafe_admin", "floor-minus-1", False, "Администратор кафе этажа -1"),
    ("cook-panda", "cook", "panda", False, "Повар Панадас-кафе"),
    ("cashier-panda", "cashier", "panda", False, "Кассир Панадас-кафе"),
    ("admin-panda", "cafe_admin", "panda", False, "Администратор Панадас-кафе"),
    ("cook-canteen", "cook", "canteen", False, "Повар Столовой"),
    ("cashier-canteen", "cashier", "canteen", False, "Кассир Столовой"),
    ("admin-canteen", "cafe_admin", "canteen", False, "Администратор Столовой"),
    ("cook-korpus-b", "cook", "korpus-b", False, "Повар столовой корпуса Б"),
    ("cashier-korpus-b", "cashier", "korpus-b", False, "Кассир столовой корпуса Б"),
    ("admin-korpus-b", "cafe_admin", "korpus-b", False, "Администратор столовой корпуса Б"),
    ("service-admin", "service_admin", None, False, "Администратор сервиса"),
]
RUSH_STUDENTS = 20
RUSH_FLOOR1_ONLY = {5, 12, 18}              # трое с отметкой «Только 1-й этаж» (таблица наплыва, шаг 11)
SHELF_CELLS = 30


def seed(db: Session, load_students: int = 0, *, campus_id: str = "v78") -> None:
    now = clock.now()
    counters = CAMPUS_CANTEENS[campus_id]
    for position, (point_id, point_name, about) in enumerate(POINTS[campus_id]):
        db.execute(
            text("""
                INSERT INTO points (id, name, about, position) VALUES (:id, :name, :about, :position)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, about = EXCLUDED.about,
                                               position = EXCLUDED.position
            """),
            {"id": point_id, "name": point_name, "about": about, "position": position},
        )
    for cafe_id, point_id, name, floor, counter, hall, cooks, _place in CAFES[campus_id]:
        # Название и точка обновляются и в базе прежнего стенда: «Буфет у главного входа» стал «Юник (1 этаж)».
        db.execute(
            text("""
                INSERT INTO cafes (id, name, floor, counter_label, hall_code, assembly_by_cook, preorder_share,
                                   counter_cap, shelf_cells, hold_min, max_cook_items, max_bags, items_per_bag,
                                   point_id)
                VALUES (:id, :name, :floor, :counter, :hall, true, 0.8, 6, :cells, 15, 5, 2, 4, :point)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, point_id = EXCLUDED.point_id
            """),
            {"id": cafe_id, "name": name, "floor": floor, "counter": counter, "hall": hall, "cells": SHELF_CELLS,
             "point": point_id},
        )
        for weekday in range(1, 8):
            db.execute(
                text("""
                    INSERT INTO cafe_hours (cafe_id, weekday, opens_at, closes_at) VALUES (:cafe, :day, :opens, :closes)
                    ON CONFLICT DO NOTHING
                """),
                {"cafe": cafe_id, "day": weekday, "opens": OPENS, "closes": CLOSES},
            )
        db.execute(
            text("""
                INSERT INTO cafe_shifts (cafe_id, starts_at, ends_at, cooks)
                SELECT :cafe, :starts, :ends, :cooks
                 WHERE NOT EXISTS (SELECT 1 FROM cafe_shifts WHERE cafe_id = :cafe)
            """),
            {"cafe": cafe_id, "starts": OPENS, "ends": CLOSES, "cooks": cooks},
        )
        for cell in range(1, SHELF_CELLS + 1):
            db.execute(
                text("INSERT INTO shelves (cafe_id, code) VALUES (:cafe, :code) ON CONFLICT DO NOTHING"),
                {"cafe": cafe_id, "code": f"{counter}-{cell}"},
            )

    for pair, starts, ends in BELLS:
        db.execute(
            text("INSERT INTO bell_schedule (pair, starts_at, ends_at) VALUES (:pair, :s, :e) ON CONFLICT DO NOTHING"),
            {"pair": pair, "s": starts, "e": ends},
        )

    for pulse_id, role, cafe_id, floor1_only, _label in ACCOUNTS:
        if cafe_id is None or cafe_id in counters:
            add_user(db, pulse_id, role, cafe_id, floor1_only, now)
    for n in range(1, RUSH_STUDENTS + 1):
        add_user(db, f"rush-{n:02d}", "student", None, n in RUSH_FLOOR1_ONLY, now)
    for n in range(1, load_students + 1):
        add_user(db, f"load-{n:03d}", "student", None, False, now)
    for pulse_id in ("student-1", "student-2"):      # «Сохранённая карта» в демо: только ID способа оплаты, без номера
        db.execute(
            text("""
                INSERT INTO saved_payment_methods (user_id, provider_method_id, title, consent_at)
                SELECT u.id, 'sim-method-' || u.pulse_id, 'Учебная карта', :now FROM users u
                 WHERE u.pulse_id = :pulse_id
                   AND NOT EXISTS (SELECT 1 FROM saved_payment_methods s WHERE s.user_id = u.id)
            """),
            {"pulse_id": pulse_id, "now": now},
        )

    if campus_id == "v78":
        replace_old_v78_menu(db)
    for (dish_id, name, cafes, price, kind, work, lead, hold, quota, halal, allergens,
         category, description) in campus_menu(campus_id):
        # У старых позиций добавляем только штатное фото. Описание администратор мог намеренно очистить.
        db.execute(
            text("""
                INSERT INTO dishes (id, name, category, description, photo_url)
                VALUES (:id, :name, :category, :description, :photo)
                ON CONFLICT (id) DO UPDATE SET photo_url = coalesce(dishes.photo_url, EXCLUDED.photo_url)
            """),
            {"id": dish_id, "name": name, "category": category, "description": description,
             "photo": PHOTOS.get(dish_id) if campus_id == "v78" else None})
        for cafe_id in cafes:
            db.execute(
                text("""
                    INSERT INTO cafe_menu (cafe_id, dish_id, price_rub, allergens, item_kind, work_min, lead_min,
                                           ready_hold_min, daily_quota, halal_confirmed_by, halal_confirmed_at)
                    VALUES (:cafe, :dish, :price, CAST(:allergens AS text[]), :kind, :work, :lead, :hold, :quota,
                            CASE WHEN :halal THEN (SELECT min(id) FROM users                -- халяль подтверждает
                                                    WHERE role = 'cafe_admin' AND cafe_id = :cafe) END,   -- админ кафе
                            CASE WHEN :halal THEN CAST(:now AS timestamptz) END)
                    ON CONFLICT DO NOTHING
                """),
                {"cafe": cafe_id, "dish": dish_id, "price": price, "allergens": allergens, "kind": kind,
                 "work": work, "lead": lead, "hold": hold, "quota": quota, "halal": halal, "now": now},
            )


def replace_old_v78_menu(db: Session) -> None:
    """Сменить ассортимент один раз, до первой загрузки нового меню в той же транзакции."""
    # Чай и сэндвич есть в обеих версиях. Присутствие остальных новых позиций означает,
    # что администратор уже мог вернуть старые блюда в продажу или изменить цены.
    new_ids = sorted(PHOTOS.keys() - OLD_V78_KEPT.keys())
    if db.scalar(text("SELECT EXISTS (SELECT 1 FROM cafe_menu WHERE dish_id = ANY(:ids))"), {"ids": new_ids}):
        return
    db.execute(text("UPDATE cafe_menu SET in_menu = false WHERE dish_id = ANY(:old)"), {"old": sorted(OLD_V78_MENU)})
    current = {d[0]: d for d in UNIFOOD_MENU}
    for dish_id, (old_name, old_description, old_price) in OLD_V78_KEPT.items():
        _id, name, _cafes, price, *_rest, description = current[dish_id]
        db.execute(text("""
            UPDATE dishes SET name = :name, description = :description
             WHERE id = :id AND name = :old AND description IS NOT DISTINCT FROM :old_description
        """), {"id": dish_id, "name": name, "description": description, "old": old_name,
               "old_description": old_description})
        db.execute(text("UPDATE cafe_menu SET price_rub = :price WHERE dish_id = :id AND price_rub = :old"),
                   {"id": dish_id, "price": price, "old": old_price})


def add_user(db: Session, pulse_id: str, role: str, cafe_id: str | None, floor1_only: bool, now) -> None:
    """Тестовый аккаунт. «Только 1-й этаж» - сразу с отметкой о согласии, как после переключателя в корзине."""
    db.execute(
        text("""
            INSERT INTO users (pulse_id, email, role, cafe_id, floor1_only, floor1_consent_at)
            VALUES (:pulse_id, :email, :role, :cafe_id, :floor1_only, CASE WHEN :floor1_only THEN CAST(:now AS timestamptz) END)
            ON CONFLICT (pulse_id) DO NOTHING
        """),
        {"pulse_id": pulse_id, "email": f"{pulse_id}@example.com", "role": role, "cafe_id": cafe_id,
         "floor1_only": floor1_only, "now": now},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Тестовые данные точек питания")
    parser.add_argument("--campus", choices=CAMPUS_CANTEENS, default="v78")
    parser.add_argument("--load-students", type=int, default=0, help="добавить студентов load-001…load-N")
    args = parser.parse_args()
    engine = make_engine(get_settings().database_url)
    with Session(engine) as db:
        seed(db, load_students=args.load_students, campus_id=args.campus)
        db.commit()
    print("Тестовые данные загружены" + (f", студентов для нагрузки: {args.load_students}" if args.load_students else ""))


if __name__ == "__main__":
    main()
