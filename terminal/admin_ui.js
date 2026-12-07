(() => {
  const preview = document.querySelector('form[action="/action/preview"]');
  if (preview) {
    const player = document.querySelector('#notice-audio');
    const status = document.querySelector('#preview-status');
    let previous;
    preview.addEventListener('submit', async event => {
      event.preventDefault();
      const submit = preview.querySelector('button');
      submit.disabled = true;
      player.pause();
      player.hidden = true;
      status.textContent = 'Generating preview…';
      try {
        const response = await fetch(preview.action, {method: 'POST', body: new FormData(preview)});
        if (!response.ok) throw new Error(await response.text());
        if (previous) URL.revokeObjectURL(previous);
        previous = URL.createObjectURL(await response.blob());
        player.src = previous;
        player.hidden = false;
        player.load();
        status.textContent = 'Preview ready.';
      } catch (error) {
        status.textContent = 'Preview failed. ' + error.message;
      } finally {
        submit.disabled = false;
      }
    });
    player.addEventListener('error', () => { status.textContent = 'This audio could not be decoded.'; });
  }
  for (const select of document.querySelectorAll('.list-toolbar select[name="size"]')) {
    select.addEventListener('change', () => select.form.requestSubmit());
  }
  const dialog = document.querySelector('#row-dialog');
  if (!dialog) return;
  const title = dialog.querySelector('#action-title');
  const list = dialog.querySelector('#action-list');
  const form = dialog.querySelector('form');
  const fields = form.querySelector('#action-fields');
  const duration = form.querySelector('#action-duration');
  const message = form.elements.message;
  const submit = form.querySelector('#action-submit');
  const notes = {
    'announce': 'Only the selected radio hears this message. If it is transmitting, playback waits for PTT release.',
    'kick': 'Ends the current session. The radio can reconnect.',
    'ban-ip': 'Applies to every radio using this internet address.',
    'ban-radio': 'Denies access to sessions matching this callsign.',
    'block-reflector': 'Disconnects active modules and prevents new links to this reflector.',
    'disconnect-reflector': 'Disconnects radios on the selected link. They can link again.',
    'rule': 'The station can continue listening while transmit is inhibited.',
    'revoke': 'Removes this transmit inhibit.'
  };
  function selectAction(action) {
    title.textContent = action.label + ' · ' + action.target;
    fields.replaceChildren();
    for (const [name, value] of Object.entries(action.fields)) {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = value;
      fields.append(input);
    }
    form.action = '/action/' + action.endpoint;
    const announcing = action.endpoint === 'announce';
    message.disabled = !announcing;
    message.value = '';
    form.querySelector('#action-message').hidden = !announcing;
    form.elements.hours.disabled = !action.timed;
    form.elements.hours.value = '1';
    duration.hidden = !action.timed;
    form.querySelector('#action-note').textContent = action.fields.mode === 'block'
      ? 'Allows new links to this reflector.' : notes[action.endpoint];
    submit.textContent = announcing ? 'Send announcement' : action.label;
    submit.disabled = false;
    list.hidden = true;
    form.hidden = false;
    const firstField = announcing ? message : action.timed ? form.elements.hours : null;
    (firstField || form.querySelector('[data-close]')).focus();
  }
  document.addEventListener('click', event => {
    const trigger = event.target.closest('button[data-actions]');
    if (!trigger) return;
    const actions = JSON.parse(trigger.dataset.actions);
    title.textContent = trigger.getAttribute('aria-label');
    list.replaceChildren();
    for (const action of actions) {
      const button = document.createElement('button');
      button.type = 'button';
      list.append(button);
      if (action.disabled) {
        button.textContent = action.label;
        button.disabled = true;
        continue;
      }
      button.textContent = action.label + ' · ' + action.target;
      button.addEventListener('click', async () => {
        if (action.endpoint !== 'copy') {
          selectAction(action);
          return;
        }
        try {
          await navigator.clipboard.writeText(action.target);
          button.textContent = 'Copied ' + action.target;
        } catch {
          const input = document.createElement('input');
          input.value = action.target;
          input.readOnly = true;
          input.setAttribute('aria-label', 'Host address to copy');
          button.replaceWith(input);
          input.select();
        }
      });
    }
    list.hidden = false;
    form.hidden = true;
    dialog.showModal();
    list.firstElementChild.focus();
  });
  dialog.querySelectorAll('[data-close]').forEach(button => {
    button.addEventListener('click', () => dialog.close());
  });
  form.addEventListener('submit', () => {
    if (!message.disabled) submit.disabled = true;
  });
})();
