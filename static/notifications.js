(() => {
  const indicators = document.querySelectorAll(
    '.notification-bell[data-count-url], .message-bell[data-count-url]',
  );
  if (!indicators.length) return;

  const updateCount = async (indicator) => {
    try {
      const response = await fetch(indicator.dataset.countUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) return;
      const data = await response.json();
      const count = Number(data.count) || 0;
      let badge = indicator.querySelector('.unread-count-badge');

      if (count > 0 && !badge) {
        badge = document.createElement('span');
        badge.className = `unread-count-badge ${indicator.dataset.badgeClass}`;
        indicator.appendChild(badge);
      }
      if (badge) {
        badge.textContent = count > 99 ? '99+' : String(count);
        if (count === 0) badge.remove();
      }
      const label = indicator.dataset.label || 'Unread items';
      indicator.setAttribute('aria-label', count ? `${label}, ${count} unread` : label);
    } catch (_error) {
      // Keep the server-rendered count if the refresh cannot reach the app.
    }
  };

  indicators.forEach((indicator) => {
    window.setInterval(() => updateCount(indicator), 15000);
  });
})();
