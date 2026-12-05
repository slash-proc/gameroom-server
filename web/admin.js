(() => {
  const $ = id => document.getElementById(id);
  let signedIn = false;

  function clearToken() {
    $('issued-token').value = '';
    $('issued-panel').hidden = true;
  }

  function showSession(authenticated) {
    signedIn = authenticated;
    $('login-panel').hidden = authenticated;
    $('admin-panel').hidden = !authenticated;
    $('sign-out').hidden = !authenticated;
    if (!authenticated) {
      clearToken();
      $('enrollment-list').replaceChildren();
      $('device-list').replaceChildren();
    }
  }

  async function api(path, method = 'GET', body) {
    const response = await fetch('/api/admin/' + path, { method, headers: {
      'Content-Type': 'application/json', 'X-Gameroom-Admin': '1',
    }, body: body === undefined ? undefined : JSON.stringify(body) });
    const result = await response.json();
    if (response.status === 401) showSession(false);
    if (!response.ok) throw new Error(result.message || 'Request failed');
    return result;
  }

  function error(error) { $('admin-status').textContent = error.message; }

  function row(target, values, action) {
    const tr = document.createElement('tr');
    for (const value of values) {
      const td = document.createElement('td');
      td.textContent = value;
      tr.append(td);
    }
    const td = document.createElement('td');
    if (action) {
      const button = document.createElement('button');
      button.className = 'admin-button';
      button.textContent = 'Revoke';
      button.addEventListener('click', async () => {
        button.disabled = true;
        try { await action(); await refresh(); }
        catch (failure) { error(failure); button.disabled = false; }
      });
      td.append(button);
    }
    tr.append(td);
    target.append(tr);
  }

  async function refresh() {
    const [enrollments, devices] = await Promise.all([api('enrollments'), api('devices')]);
    if (!signedIn) return;
    $('enrollment-list').replaceChildren();
    for (const record of enrollments.enrollments) {
      row($('enrollment-list'), [record.name, record.status, new Date(record.expires_at * 1000).toLocaleString()],
          record.status === 'Pending' ? () => api('enrollments/' + record.id, 'DELETE') : null);
    }
    if (!enrollments.enrollments.length) row($('enrollment-list'), ['No enrollments', '', '']);
    $('device-list').replaceChildren();
    for (const device of devices.devices) {
      row($('device-list'), [device.name, device.connected ? 'Connected' : 'Offline', device.discord_user_id || 'Unlinked'],
          () => api('devices/' + device.id, 'DELETE'));
    }
    if (!devices.devices.length) row($('device-list'), ['No presenters', '', '']);
  }

  $('login-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    const token = $('admin-token').value;
    $('admin-token').value = '';
    try {
      await api('session', 'POST', { token });
      showSession(true);
      $('admin-status').textContent = '';
      await refresh();
    } catch (failure) { error(failure); }
    finally { button.disabled = false; }
  });

  $('enrollment-form').addEventListener('submit', async event => {
    event.preventDefault();
    event.submitter.disabled = true;
    clearToken();
    try {
      const result = await api('enrollments', 'POST', { name: $('presenter-name').value,
        expires_in: Number($('enrollment-expiry').value) });
      $('issued-token').value = result.enrollment_token;
      $('issued-panel').hidden = false;
      $('admin-status').textContent = '';
      await refresh();
    } catch (failure) { error(failure); }
    finally { event.submitter.disabled = false; }
  });

  $('copy-token').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText($('issued-token').value); $('admin-status').textContent = 'Token copied'; }
    catch { $('issued-token').select(); $('admin-status').textContent = 'Select and copy the token'; }
  });
  $('clear-token').addEventListener('click', clearToken);
  $('sign-out').addEventListener('click', async () => {
    try { await api('session', 'DELETE'); showSession(false); $('admin-status').textContent = ''; }
    catch (failure) { error(failure); }
  });
  window.addEventListener('pagehide', clearToken);
  api('session').then(async session => { showSession(session.authenticated); if (signedIn) await refresh(); }).catch(error);
  setInterval(() => { if (signedIn) refresh().catch(error); }, 10000);
})();
