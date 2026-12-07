"""Common list search and pagination controls."""

from html import escape as h
from urllib.parse import urlencode

PAGE_SIZES = (10, 25, 50, 100)


def page_size(query):
    size = int(query.get("size", PAGE_SIZES[0]))
    if size not in PAGE_SIZES:
        raise ValueError("Choose 10, 25, 50, or 100 entries.")
    return size


def entries_select(size):
    options = "".join(
        f'<option value="{n}"{" selected" if n == size else ""}>{n}</option>'
        for n in PAGE_SIZES
    )
    return f'<label>Show entries<select name="size">{options}</select></label>'


def pagination(page, pages, params):
    def link(n, label, relation=""):
        url = urlencode(params | {"page": n})
        return f'<a href="?{h(url)}" {relation}>{h(str(label))}</a>'

    numbers = {1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)}
    links = [link(page - 1, "← Prev", 'rel="prev"') if page > 1 else '<span>← Prev</span>']
    previous = 0
    for n in sorted(numbers):
        if n > previous + 1:
            links.append('<span aria-hidden="true">…</span>')
        links.append(f'<span aria-current="page">{n}</span>' if n == page else link(n, n))
        previous = n
    links.append(link(page + 1, "Next →", 'rel="next"') if page < pages else '<span>Next →</span>')
    return '<nav class="pagination" aria-label="Result pages">' + "".join(links) + "</nav>"


def bounds(number, total, size):
    pages = max(1, (total + size - 1) // size)
    page = max(1, min(int(number), pages))
    return page, pages, (page - 1) * size


def list_controls(query, rows, key):
    text = query.get("q", "").strip()
    size = page_size(query)
    matched = [row for row in rows if text.casefold() in key(row).casefold()]
    page, pages, start = bounds(query.get("page", 1), len(matched), size)
    controls = ('<form class="list-toolbar"><label>Search<input type="search" name="q" '
                f'value="{h(text)}" maxlength="128"></label>' + entries_select(size)
                + '<button>Apply</button></form>')
    pager = pagination(page, pages, {"q": text, "size": size}) if matched else ""
    return controls, matched[start:start + size], pager
