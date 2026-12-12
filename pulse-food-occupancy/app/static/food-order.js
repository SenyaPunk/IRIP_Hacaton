// Раздел получает отдельный контейнер и выбранный корпус из /api/campuses.
export function renderOrder(root, campus) {
  const placeholder = document.createElement('div');
  placeholder.className = 'orderPlaceholder';
  const title = document.createElement('h2');
  title.textContent = 'Заказы пока недоступны';
  const description = document.createElement('p');
  description.className = 'hint';
  description.textContent = `Здесь появится меню столовых и буфетов корпуса ${campus.code}.`;
  placeholder.append(title, description);
  root.replaceChildren(placeholder);
}
