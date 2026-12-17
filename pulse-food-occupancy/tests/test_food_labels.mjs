import assert from 'node:assert/strict';
import test from 'node:test';
import { foodText, pickupPlace, splitPlace } from '../app/static/food-labels.js';

test('Оба Юника различаются только этажом, включая старые билеты и табло', () => {
  for (const [floor, counter] of [[1, 'А'], [-1, 'Б']]) {
    const old = 'Юник \u00b7 ' + String(floor).replace('-', '\u2212') + ' этаж';
    const title = 'Юник (' + floor + ' этаж)';
    assert.deepEqual(splitPlace(old), splitPlace(title));
    for (const data of [{}, { name: old }, { cafe_name: title }, { point_id: 'unik' }]) {
      const location = pickupPlace({ ...data, floor, counter }, 'v78');
      assert.deepEqual(location, { name: 'Юник', title, detail: 'Этаж ' + floor, address: 'Юник, этаж ' + floor });
    }
  }
});

test('Сохраняются обозначения других кафе и корректно читаются старые разделители', () => {
  const panadas = pickupPlace({ name: 'Панадас-кафе', floor: 1, counter: 'В' }, 'v78');
  assert.equal(panadas.address, 'Панадас-кафе, этаж 1, стойка В');
  assert.equal(pickupPlace({ id: 'floor-1', floor: 1, counter: 'А' }, 's20').detail, 'Стойка А, этаж 1');
  assert.equal(foodText('Выдача \u2014 12:15\u201312:20 \u00b7 этаж \u22121'), 'Выдача - 12:15-12:20 / этаж -1');
});
