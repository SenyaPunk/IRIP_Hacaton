// Рисуем билет локально. Токен не передаётся сторонним сервисам.
import qrcode from './vendor/qrcode.js';

export async function qrDataURL(token) {
  const code = qrcode(0, 'M');
  code.addData(token);
  code.make();
  return code.createDataURL(8, 32);
}
