import assert from 'node:assert/strict';
import test from 'node:test';
import { createLiveCountFilter } from '../app/static/camera-count.js';

const sequences = [
  ['empty room', [0, 0, 0], [0, 0, 0]],
  ['one missed frame', [6, 6, 5, 6], [6, 6, 6, 6]],
  ['one false extra person', [5, 5, 6, 5], [5, 5, 5, 5]],
  ['one empty detection in a crowd', [8, 8, 0, 8], [8, 8, 8, 8]],
  ['new people are visible twice', [3, 5, 5, 5], [3, 3, 5, 5]],
  ['stable departure', [8, 6, 6, 6], [8, 8, 6, 6]],
  ['entrance and departure', [0, 4, 4, 0, 0], [0, 0, 4, 4, 0]],
  ['counts are sorted numerically', [10, 9, 8, 7], [10, 10, 9, 8]],
];

for (const [name, raw, expected] of sequences) {
  test(name, () => {
    const update = createLiveCountFilter();
    assert.deepEqual(raw.map((count, i) => update(count, i * 250)), expected);
  });
}

test('a resumed stream discards old samples', () => {
  const update = createLiveCountFilter();
  assert.equal(update(8, 0), 8);
  assert.equal(update(8, 250), 8);
  assert.equal(update(1, 2500), 1);
});

test('camera sessions do not share counts', () => {
  const first = createLiveCountFilter();
  const second = createLiveCountFilter();
  assert.equal(first(8, 0), 8);
  assert.equal(second(2, 0), 2);
  assert.equal(first(7, 250), 8);
  assert.equal(second(3, 250), 2);
});
