(() => {
  const card = document.getElementById('push-alert-card');
  if (!card) return;

  const button = card.querySelector('[data-push-toggle]');
  const status = card.querySelector('[data-push-status]');
  const publicKey = card.dataset.publicKey;
  const csrfToken = card.dataset.csrfToken;
  let registration = null;
  let subscription = null;
  let busy = false;
  let disabledByPermission = false;

  const setStatus = (message) => { status.textContent = message; };
  const setButton = (label, disabled = false) => {
    button.textContent = label;
    button.disabled = disabled || busy || disabledByPermission;
  };

  const decodeApplicationKey = (key) => {
    const padded = key.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - key.length % 4) % 4);
    return Uint8Array.from(window.atob(padded), (character) => character.charCodeAt(0));
  };

  const sendJson = async (url, body) => {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error('Could not update notification settings.');
    return response.json();
  };

  const refresh = async () => {
    if (!window.isSecureContext || !('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
      setStatus('Phone alerts need a secure site and a browser that supports push notifications.');
      setButton('Unavailable', true);
      return;
    }
    if (!publicKey) {
      setStatus('Phone alerts are not configured on this server yet.');
      setButton('Unavailable', true);
      return;
    }

    if (Notification.permission === 'denied') {
      disabledByPermission = true;
      setStatus('Notifications are blocked in your browser settings. Allow them for Gather to turn on phone alerts.');
      setButton('Blocked', true);
      return;
    }

    try {
      registration = await navigator.serviceWorker.register('/service-worker.js');
      await navigator.serviceWorker.ready;
      subscription = await registration.pushManager.getSubscription();
      if (subscription && Notification.permission === 'granted') {
        await sendJson(card.dataset.subscribeUrl, { subscription: subscription.toJSON() });
        setStatus('Phone alerts are on for messages, likes, comments, and new followers.');
        setButton('Turn off');
      } else {
        setStatus('Get an alert when a message or activity arrives, even when Gather is closed.');
        setButton('Turn on');
      }
    } catch (_error) {
      setStatus('Could not set up phone alerts. Check your connection and try again.');
      setButton('Try again');
    }
  };

  button.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    button.disabled = true;
    try {
      if (subscription) {
        await sendJson(card.dataset.unsubscribeUrl, { endpoint: subscription.endpoint });
        await subscription.unsubscribe();
        subscription = null;
        setStatus('Phone alerts are off. You can turn them on again any time.');
        setButton('Turn on');
        return;
      }

      let permission = Notification.permission;
      if (permission === 'default') permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        disabledByPermission = permission === 'denied';
        setStatus(permission === 'denied'
          ? 'Notifications are blocked in your browser settings. Allow them for Gather to turn on phone alerts.'
          : 'Allow notifications to get alerts while Gather is closed.');
        setButton(permission === 'denied' ? 'Blocked' : 'Turn on', permission === 'denied');
        return;
      }

      registration = registration || await navigator.serviceWorker.register('/service-worker.js');
      subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: decodeApplicationKey(publicKey),
      });
      await sendJson(card.dataset.subscribeUrl, { subscription: subscription.toJSON() });
      setStatus('Phone alerts are on for messages, likes, comments, and new followers.');
      setButton('Turn off');
    } catch (_error) {
      setStatus('Could not change phone alerts. Check your connection and try again.');
      setButton(subscription ? 'Turn off' : 'Try again');
    } finally {
      busy = false;
      button.disabled = disabledByPermission;
    }
  });

  refresh();
})();
