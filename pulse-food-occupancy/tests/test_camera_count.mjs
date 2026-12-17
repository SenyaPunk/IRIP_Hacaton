import assert from 'node:assert/strict';
import test from 'node:test';
import { createLiveCountFilter, createLiveProfile } from '../app/static/camera-count.js';
import { sendCameraFrame } from '../app/static/camera-frame.js';

test('Камера сотрудника отправляет сессию только при записи в свой зал или очередь', async t => {
  const post = t.mock.method(globalThis, 'fetch', async () => new Response('{}'));
  const jpeg = new Blob(['frame'], { type: 'image/jpeg' });
  const { signal } = new AbortController();
  for (const [record, live, path, credentials] of [
    [{ canteenId: 2, target: 'hall' }, true, '/api/canteens/2/count/frame?target=hall', 'same-origin'],
    [{ canteenId: 2, target: 'queue' }, true, '/api/canteens/2/count/frame?target=queue', 'same-origin'],
    [null, true, '/api/camera-test/count?mode=live', 'omit'],
    [null, false, '/api/camera-test/count?mode=photo', 'omit'],
  ]) {
    await sendCameraFrame({ record, live, jpeg, signal });
    const [url, options] = post.mock.calls.at(-1).arguments;
    assert.equal(url, path);
    assert.equal(options.credentials, credentials);
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.redirect, 'error');
    assert.equal(new Headers(options.headers).has('Authorization'), false);
    assert.equal(options.body.get('file').type, 'image/jpeg');
    assert.equal(options.signal, signal);
  }
});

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

test('slow frames do not shrink a crowd, and a new camera starts fresh', () => {
  const profile = createLiveProfile();
  const group = Array(10).fill({ w: 0.08, h: 0.1, confidence: 0.7 });
  for (let i = 0; i < 5; i++) {
    assert.deepEqual(profile(group, 460), { edge: 960, quality: 0.85, crowded: true });
  }
  assert.equal(createLiveProfile()().crowded, false);
  assert.equal(profile(group.slice(1), 300).edge, 800);
  assert.equal(profile([], 300).edge, 800);
  assert.equal(profile([], 300).edge, 640);
  for (let i = 0; i < 5; i++) profile([], 90);
  profile([], 170);
  for (let i = 0; i < 7; i++) assert.equal(profile([], 90).edge, 640);
  assert.equal(profile([], 90).edge, 800);
});
