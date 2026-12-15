// Пока сервер не подтвердил доступность предзаказа, показываем только загрузку.
export function foodAccess(campus, hash) {
  const enabled = campus?.order_enabled === true;
  return {
    enabled,
    ordering: enabled && hash === '#order',
    redirect: !enabled && hash === '#order',
  };
}
