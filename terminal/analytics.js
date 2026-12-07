// The URL carries UTC bounds. Calendar controls and log timestamps use the operator's time zone.
const picker = document.querySelector('.period-picker');
const openPeriod = document.querySelector('#period-open');
const periodDialog = document.querySelector('.period-dialog');
const from = document.querySelector('#period-start');
const to = document.querySelector('#period-end');
const start = new Date(Number(picker.dataset.start) * 1000);
const end = new Date(Number(picker.dataset.end) * 1000);
const dateFormat = new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short'
});
const logFormat = new Intl.DateTimeFormat(undefined, {
    dateStyle: 'short', timeStyle: 'medium'
});

function localInput(date) {
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}

function applyPeriod(first, last) {
    const url = new URL(location.href);
    url.searchParams.delete('after');
    url.searchParams.delete('page');
    url.searchParams.delete('days');
    url.searchParams.set('start', Math.floor(first.getTime() / 1000));
    url.searchParams.set('end', Math.ceil(last.getTime() / 1000));
    location.assign(url);
}

openPeriod.textContent = dateFormat.formatRange(start, end);
openPeriod.onclick = () => {
    from.value = localInput(start);
    to.value = localInput(end);
    to.setCustomValidity('');
    periodDialog.showModal();
};
document.querySelector('#period-zone').textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
document.querySelector('#period-cancel').onclick = () => periodDialog.close();
document.querySelector('#period-form').onsubmit = event => {
    event.preventDefault();
    const first = new Date(from.value);
    const last = new Date(to.value);
    if (last <= first || last - first > 366 * 86400000) {
        to.setCustomValidity('Choose an end after the start, within 366 days.');
        to.reportValidity();
        return;
    }
    applyPeriod(first, last);
};
periodDialog.oninput = () => to.setCustomValidity('');
for (const button of picker.querySelectorAll('[data-step]')) {
    button.onclick = () => {
        const step = Number(button.dataset.step);
        if (localInput(start).endsWith('T00:00:00') && localInput(end).endsWith('T00:00:00')) {
            // Keep calendar periods aligned over DST and unequal month lengths.
            const first = new Date(step < 0 ? start : end);
            const last = new Date(first);
            if (start.getDate() === 1 && end.getDate() === 1) {
                const months = (end.getFullYear() - start.getFullYear()) * 12
                    + end.getMonth() - start.getMonth();
                if (step < 0) first.setMonth(first.getMonth() - months);
                else last.setMonth(last.getMonth() + months);
            } else {
                const days = Math.round((end - start) / 86400000);
                if (step < 0) first.setDate(first.getDate() - days);
                else last.setDate(last.getDate() + days);
            }
            applyPeriod(first, last);
        } else {
            const distance = step * (end - start);
            applyPeriod(new Date(+start + distance), new Date(+end + distance));
        }
    };
}
for (const button of periodDialog.querySelectorAll('[data-period]')) {
    button.onclick = () => {
        const key = button.dataset.period;
        const last = new Date(Math.floor(Date.now() / 1000) * 1000);
        const first = new Date(last);
        first.setHours(0, 0, 0, 0);
        if (key === 'today') {
            last.setTime(+first);
            last.setDate(last.getDate() + 1);
        } else if (key === 'yesterday') {
            last.setTime(+first);
            first.setDate(first.getDate() - 1);
        } else if (key === 'week') {
            first.setDate(first.getDate() - (first.getDay() + 6) % 7);
            last.setTime(+first);
            last.setDate(last.getDate() + 7);
        } else if (key === 'month') {
            first.setDate(1);
            last.setTime(+first);
            last.setMonth(last.getMonth() + 1);
        } else if (key === 'year') {
            first.setMonth(0, 1);
            last.setTime(+first);
            last.setFullYear(last.getFullYear() + 1);
        } else {
            const unit = key.endsWith('h') ? 3600000 : 86400000;
            first.setTime(+last - parseInt(key, 10) * unit);
        }
        applyPeriod(first, last);
    };
}

function localizeTimes(container) {
    for (const stamp of container.querySelectorAll('time[datetime]')) {
        const date = new Date(stamp.dateTime);
        stamp.textContent = logFormat.format(date);
        stamp.title = date.toUTCString();
    }
}
localizeTimes(document);

// Only cursors and measured heights survive eviction; fetched markup is disposable.
function windowLog(more) {
    const initial = document.querySelector('#log-rows');
    const table = initial.closest('table');
    const status = document.querySelector('#log-status');
    const pages = [];
    const maxPages = 10;
    let first = 0, last = 0, next = more.href;
    let loading = false, failed = null, scheduled = false;

    function spacer() {
        const group = document.createElement('tbody');
        group.className = 'log-spacer';
        group.setAttribute('aria-hidden', 'true');
        const cell = group.insertRow().insertCell();
        cell.colSpan = table.tHead.rows[0].cells.length;
        group.hidden = true;
        return {group, cell};
    }
    const above = spacer(), below = spacer();
    initial.before(above.group);
    initial.after(below.group);
    const initialUrl = new URL(next);
    initialUrl.searchParams.delete('after');
    const currentCursor = new URL(location.href).searchParams.get('after');
    if (currentCursor) initialUrl.searchParams.set('after', currentCursor);
    pages.push({url: initialUrl.href, body: initial, height: 0});

    function gap(spacer, begin, end) {
        let height = 0;
        for (let i = begin; i < end; i++) height += pages[i].height;
        spacer.cell.style.height = height + 'px';
        spacer.group.hidden = !height;
    }
    function evict(begin, end) {
        for (let i = begin; i <= end; i++) {
            const page = pages[i];
            page.height = page.body.getBoundingClientRect().height;
            page.expanded = Array.from(page.body.querySelectorAll('details[open]'),
                detail => detail.closest('tr').sectionRowIndex);
        }
        for (let i = begin; i <= end; i++) {
            pages[i].body.remove();
            pages[i].body = null;
        }
    }
    function install(i, body) {
        if (i < first - 1 || i > last + 1) {
            evict(first, last);
            first = last = i;
        } else if (i < first) {
            if (last - first + 1 === maxPages) {
                evict(last, last);
                last--;
            }
            first = i;
        } else {
            if (last - first + 1 === maxPages) {
                evict(first, first);
                first++;
            }
            last = i;
        }
        pages[i].body = body;
        for (const index of pages[i].expanded || []) {
            const detail = body.rows[index]?.querySelector('details');
            if (detail) detail.open = true;
        }
        (i < last ? pages[i + 1].body : below.group).before(body);
        gap(above, 0, first);
        gap(below, last + 1, pages.length);
    }
    async function load(i) {
        if (loading) return;
        const address = pages[i]?.url || next;
        if (!address) return;
        loading = true;
        failed = null;
        try {
            const url = new URL(address, location.href);
            url.pathname = '/analytics/rows';
            const response = await fetch(url);
            if (!response.ok) throw new Error();
            const result = await response.json();
            const body = document.createElement('tbody');
            body.innerHTML = result.rows;
            localizeTimes(body);
            if (i === pages.length) {
                next = result.next;
                if (body.rows.length) pages.push({url: address, height: 0, body: null});
            }
            if (i < pages.length) install(i, body);
            more.hidden = !next;
            if (next) more.href = next;
            status.textContent = next ? '' : 'End of results.';
        } catch {
            failed = i;
            status.classList.add('load-error');
            status.textContent = 'Could not load entries.';
            const retry = document.createElement('button');
            retry.textContent = 'Retry';
            retry.onclick = () => load(i);
            status.append(' ', retry);
        } finally {
            loading = false;
            if (failed === null) {
                status.classList.remove('load-error');
                schedule();
            }
        }
    }
    function pageAt(begin, end, offset) {
        let i = begin;
        while (i + 1 < end && offset >= pages[i].height) {
            offset -= pages[i].height;
            i++;
        }
        return i;
    }
    function update() {
        scheduled = false;
        if (loading || failed !== null) return;
        // Handle both ordinary scrolling and a scrollbar jump into evicted history.
        if (first > 0) {
            const box = above.group.getBoundingClientRect();
            if (box.top < innerHeight && box.bottom > 0)
                return load(pageAt(0, first, Math.max(0, -box.top)));
        }
        if (last + 1 < pages.length) {
            const box = below.group.getBoundingClientRect();
            if (box.top < innerHeight && box.bottom > 0)
                return load(pageAt(last + 1, pages.length, Math.max(0, -box.top)));
        }
        if (next && more.getBoundingClientRect().top <= innerHeight)
            load(pages.length);
    }
    function schedule() {
        if (!scheduled) {
            scheduled = true;
            requestAnimationFrame(update);
        }
    }
    more.onclick = event => { event.preventDefault(); load(pages.length); };
    window.addEventListener('scroll', schedule, {passive: true});
    window.addEventListener('resize', schedule);
    schedule();
}
const more = document.querySelector('#more-rows');
if (more) windowLog(more);
