export function setupAccount({ onChange, onStaff, isFood }) {
  const $ = id => document.getElementById(id);
  const dialog = $('accountDialog');
  const form = $('login');
  const { display_name: name, username, password } = form.elements;
  const modes = $('accountModes');
  const switchRole = $('switchAccountRole');
  const error = $('accountError');
  let mode = 'login';
  let email = '';

  function setUser(user) {
    const staff = user?.role === 'staff';
    $('roleLabel').textContent = staff ? 'Оператор' : user?.display_name || 'Войти';
    $('profile').title = user ? 'Профиль' : 'Вход и регистрация';
    $('accountName').textContent = user?.display_name || '';
    $('accountUsername').textContent = user?.username || '';
    $('accountDetails').hidden = !user;
    $('accountAccess').hidden = switchRole.hidden = Boolean(user);
    $('openStaff').hidden = !staff || !isFood;
    if (user) $('accountTitle').textContent = 'Профиль';
  }

  function clearError() {
    error.hidden = true;
    form.querySelector('[aria-invalid]')?.removeAttribute('aria-invalid');
  }

  function fail(message, field) {
    error.textContent = message;
    error.hidden = false;
    if (field) {
      field.setAttribute('aria-invalid', 'true');
      field.focus();
      field.select();
    }
    error.scrollIntoView({ block: 'nearest' });
  }

  function revealPassword(show) {
    password.type = show ? 'text' : 'password';
    $('togglePassword').setAttribute('aria-label', show ? 'Скрыть пароль' : 'Показать пароль');
  }

  function selectMode(next) {
    const staff = next === 'staff';
    const register = next === 'register';
    if (mode !== 'staff') email = username.value;
    mode = next;
    clearError();
    $('accountTitle').textContent = staff ? 'Вход для сотрудников' : 'Профиль';
    modes.hidden = staff;
    for (const button of modes.children) button.setAttribute('aria-pressed', button.dataset.mode === mode);
    $('accountNameField').hidden = name.disabled = !register;
    $('usernameLabel').textContent = staff ? 'Логин' : 'Электронная почта';
    username.type = staff ? 'text' : 'email';
    username.value = staff ? 'staff' : email;
    password.value = '';
    revealPassword(false);
    password.autocomplete = register ? 'new-password' : 'current-password';
    password.placeholder = register ? 'Не менее 8 символов' : '';
    $('accountSubmit').textContent = register ? 'Зарегистрироваться' : 'Войти';
    switchRole.textContent = staff ? 'Войти как студент' : 'Войти как сотрудник';
    if (dialog.open) (staff ? password : register ? name : username).focus();
  }

  function open(initialMode = 'login') {
    clearError();
    if ($('accountDetails').hidden) selectMode(initialMode);
    dialog.showModal();
    if (!$('accountAccess').hidden && matchMedia('(pointer: fine)').matches) {
      (mode === 'register' ? name : username).focus();
    }
  }

  async function submit(action, payload) {
    if (dialog.hasAttribute('aria-busy')) return;
    clearError();
    const buttons = dialog.querySelectorAll('button:not(.close)');
    const submitButton = action === 'logout' ? $('logout') : $('accountSubmit');
    const label = submitButton.textContent;
    const pending = { login: 'Входим…', register: 'Создаём профиль…', logout: 'Выходим…' }[action];
    dialog.setAttribute('aria-busy', 'true');
    for (const button of buttons) button.disabled = true;
    submitButton.textContent = pending;
    try {
      const response = await fetch('/api/auth/' + action, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Food-Session': 'cookie' },
        body: JSON.stringify(payload),
      });
      if (!response.ok && !(action === 'logout' && response.status === 401)) {
        const { detail } = await response.json().catch(() => ({}));
        const field = response.status === 409 ? username : response.status === 401 && action === 'login' ? password : null;
        if (dialog.open && submitButton.textContent === pending) {
          fail(typeof detail === 'string' ? detail : 'Не удалось выполнить запрос. Попробуйте ещё раз.', field);
        }
        return;
      }
    } catch {
      if (dialog.open) fail('Нет связи с сервером. Проверьте подключение и попробуйте ещё раз.');
      return;
    } finally {
      dialog.removeAttribute('aria-busy');
      for (const button of buttons) button.disabled = false;
      if (submitButton.textContent === pending) submitButton.textContent = label;
    }
    onChange();
  }

  form.oninput = clearError;
  form.onsubmit = event => {
    event.preventDefault();
    const register = mode === 'register';
    if (register && !name.value.trim()) return fail('Укажите имя.', name);
    if (register && /[<>]/.test(name.value)) return fail('Уберите угловые скобки из имени.', name);
    if (!username.value.trim()) return fail(mode === 'staff' ? 'Укажите логин.' : 'Укажите электронную почту.', username);
    if (mode !== 'staff' && (username.validity.typeMismatch || !/@.+\.[a-z]{2,}$/i.test(username.value))) {
      return fail('Проверьте адрес электронной почты.', username);
    }
    if (!password.value.trim()) return fail('Введите пароль.', password);
    if (register && [...password.value].length < 8) return fail('Пароль должен содержать не менее 8 символов.', password);
    const payload = { username: username.value.trim(), password: password.value };
    if (register) payload.display_name = name.value.trim();
    submit(register ? 'register' : 'login', payload);
  };
  for (const button of modes.children) {
    button.onclick = () => { if (mode !== button.dataset.mode) selectMode(button.dataset.mode); };
  }
  switchRole.onclick = () => selectMode(mode === 'staff' ? 'login' : 'staff');
  $('togglePassword').onclick = () => revealPassword(password.type === 'password');
  $('profile').onclick = () => open();
  $('openStaff').onclick = onStaff;
  $('logout').onclick = () => submit('logout', {});
  dialog.addEventListener('close', () => {
    form.reset();
    email = '';
    revealPassword(false);
    clearError();
  });
  return { setUser, open };
}
