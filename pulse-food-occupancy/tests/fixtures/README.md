# Синтетические кадры для проверки подсчёта

| Файл | Видимых людей | Сцена |
|---|---:|---|
| `cafeteria_6.jpg` | 6 | Сидящие и стоящие люди на разных расстояниях |
| `cafeteria_8.jpg` | 8 | Общий план со столами и стойкой |
| `canteen_8.jpg` | 8 | Тот же зал, фигуры дополнительно уменьшены |
| `queue_7.jpg` | 7 | Очередь, частичное перекрытие фигур и сидящие рядом люди |
| `portrait_3.jpg` | 3 | Вертикальный кадр с человеком у камеры и двумя позади |
| `panorama_5.jpg` | 5 | Широкий кадр с коридором, стойкой и окнами |
| `empty_cafe.jpg` | 0 | Пустой зал со стульями, одеждой и сумкой |
| `jackets_wide.jpg` | 0 | Пустая столовая: зимние куртки на стульях, рюкзаки и вешалка с верхней одеждой |
| `jacket_closeup.jpg` | 0 | Крупный план пустого стула с пуховиком и худи, наброшенными на спинку (силуэт сидящего) |

Сцены созданы встроенным ImageGen. В автотестах проверяются зеркалирование, слабое и яркое освещение, размытие, сжатие JPEG и уменьшение разрешения. Также проверяется, что рамки охватывают разных людей, когда общий счёт совпадает с разметкой.

<details>
<summary>Промпты ImageGen</summary>

> Synthetic test frame for computer-vision people counting. Generate a single landscape 16:9 photorealistic fictional cafeteria security camera frame, 1536 pixels wide or higher. Exactly six fictional adult humans: two seated near camera from side or behind, two seated together at middle distance with partial table occlusion, two very small standing or seated at the back on opposite sides. No additional humans or human images, clear separation at different x locations. No recognizable real location or people, no faces looking at camera, no logos or text, no surveillance timestamps. Mounted high in a corner looking down, broad field of view, ordinary diffuse institutional light. Only the frame, no collage. Internal model test asset.

> Synthetic 16:9 test frame for a people-counting computer vision regression, a wide high ceiling-mounted camera aimed at a fictional university dining hall (no university logos, text, identifiable real persons or real site). Most of the image is empty foreground tables and chairs. Exactly eight adults, all clustered in the far half of the hall, each small in frame, each clothed in a distinguishable color: four adults sitting pairwise at two far tables, two standing in an aisle, two at the distant serving counter. Their heads and torsos are readable but their faces are very small. No additional people, no reflections of people, no pictures or posters of people. Photorealistic generic camera perspective, soft ordinary light.

> Synthetic person detection test fixture. A single 16:9 ordinary wide-angle indoor camera image of a fictional small cafeteria waiting line with exactly seven adult fictional people, all present and distinguishable by separate heads (two people partly hidden behind other people, torsos overlapping in projection, while at least upper arms and head of each are visible). Five in an irregular staggered line near counter, and two sitting side-by-side at a table. Place most people fairly near the camera, taking 35-65% of image height, not tiny. Tell all individual people apart visually using different garment colors. An otherwise empty small generic cafeteria, eye level camera. Photorealistic. No mirrors, poster people, mannequin, logos, signage, text, watermarks or extra people.

> A single vertical 3:4 photo for an entirely synthetic computer vision fixture. Ordinary front-facing webcam view of fictional people indoors in a plain lounge, exactly three adults: in the center-left a man seated close to the camera partly cropped at his waist, on the right a woman standing slightly behind him with some torso occlusion but her head clearly separate, and a third adult visible in profile in the far background to the left of the first man. Their heads all well separated, countable at a glance. No other people, posters, reflections, text, screens, or logos. Natural photorealistic webcam color and texture, diffuse indoor evening light. Fictional people and location.

> A pair of synthetic 16:9 camera test frames stacked vertically in one image, each with a wide landscape 16:9 aspect and an invisible hard boundary exactly at midheight. Same generic fictional university cafeteria counter, dark chairs and bright windows. In top half exactly five small fictional adults scattered left-to-right at clearly different positions: one in a left corridor, one seated left of center, one standing center, one seated right of center, one far right. In bottom half show the same made-up location and camera without any people. Include in both halves ordinary chairs, coat-like objects and bags as background distractors. No logos, words, signatures, split markings, rulers, faces looking into camera, reflections, or photos of people. Photorealistic camera textures. Visual assets for an internal synthetic person detector benchmark.

</details>

## Настоящие записи камер (`real/`)

Кадры и трёхсекундный ролик взяты из открытого набора [Intel sample-videos](https://github.com/intel-iot-devkit/sample-videos) (Intel Corporation, лицензия [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)): `store-aisle-detection.mp4`, `people-detection.mp4`, `one-by-one-person-detection.mp4`. Кадры сохранены без изменений, кроме сжатия JPEG, ролик `store_aisle_5_people.mp4` — каждый шестой кадр отрезка 1960–2140 исходного видео. Людей на каждом кадре отметили вручную.

| Файл | Людей | Что проверяет |
|---|---:|---|
| `store-aisle-detection_00392.jpg` | 1 | Человек у края кадра, видна половина |
| `store-aisle-detection_01176.jpg` | 3 | Люди близко друг к другу у полки |
| `store-aisle-detection_01960.jpg` | 5 | Ближние и дальние фигуры, частичное перекрытие |
| `store-aisle-detection_02744.jpg` | 4 | Один человек присел |
| `store-aisle-detection_03528.jpg` | 5 | Дальний ряд у стеллажей |
| `people-detection_00298.jpg` | 0 | Пустой зал, камера «рыбий глаз» |
| `people-detection_00536.jpg` | 1 | Человек в движении, искажение объектива |
| `one-by-one-person-detection_00697.jpg` | 1 | Видна только нога у края кадра |
| `store_aisle_5_people.mp4` | 5 | Загрузка видео оператором: 8 кадров, медиана |
