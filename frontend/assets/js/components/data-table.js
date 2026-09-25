// <data-table page-size="10" searchable row-clickable caption-key="…" empty-key="…">
// Properties:
//   columns = [{ key, labelKey, align: 'end', sortable, render(row) → string|Node,
//                sortValue(row), searchValue(row) }]
//   rows    = [...]
//   state   = 'loading' | 'ready' | 'error'
// Events: `row-select` (detail = row), `retry` (from the error state).
import { define, h, icon, onLanguageChange } from '../core/dom.js';
import { t } from '../core/i18n.js';

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

export function compareValues(a, b) {
  if (a === b) return 0;
  if (a === null || a === undefined) return 1; // empty values last
  if (b === null || b === undefined) return -1;
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return collator.compare(String(a), String(b));
}

export class DataTable extends HTMLElement {
  #columns = [];
  #rows = [];
  #state = 'ready';
  #sortKey = null;
  #sortDir = 'ascending';
  #page = 1;
  #query = '';
  #dispose = null;
  #parts = null;

  set columns(value) {
    this.#columns = value ?? [];
    this.#build();
  }

  set rows(value) {
    this.#rows = value ?? [];
    this.#state = 'ready';
    this.#page = 1;
    this.#update();
  }

  get rows() {
    return this.#rows;
  }

  set state(value) {
    this.#state = value;
    this.#update();
  }

  get pageSize() {
    return Number(this.getAttribute('page-size')) || 10;
  }

  connectedCallback() {
    this.#dispose = onLanguageChange(() => this.#build());
    this.#build();
  }

  disconnectedCallback() {
    this.#dispose?.();
  }

  #cellValue(col, row, kind) {
    if (kind === 'sort' && col.sortValue) return col.sortValue(row);
    if (kind === 'search' && col.searchValue) return col.searchValue(row);
    return row[col.key];
  }

  /** Rows after search + sort (before paging). */
  #visibleRows() {
    let rows = this.#rows;
    const q = this.#query.trim().toLowerCase();
    if (q) {
      rows = rows.filter((row) =>
        this.#columns.some((c) =>
          String(this.#cellValue(c, row, 'search') ?? '')
            .toLowerCase()
            .includes(q),
        ),
      );
    }
    const col = this.#columns.find((c) => c.key === this.#sortKey);
    if (col) {
      const dir = this.#sortDir === 'ascending' ? 1 : -1;
      rows = [...rows].sort(
        (a, b) =>
          dir * compareValues(this.#cellValue(col, a, 'sort'), this.#cellValue(col, b, 'sort')),
      );
    }
    return rows;
  }

  #build() {
    if (!this.isConnected) return;
    const search = this.hasAttribute('searchable')
      ? h('input', {
          type: 'search',
          class: 'input',
          value: this.#query,
          placeholder: t('table.search_placeholder'),
          'aria-label': t('common.search'),
          onInput: (e) => {
            this.#query = e.target.value;
            this.#page = 1;
            this.#update();
          },
        })
      : null;

    const captionKey = this.getAttribute('caption-key');
    const count = h('span', { class: 'muted text-sm' });
    const thead = h('thead');
    const tbody = h('tbody');
    const footer = h('div', { class: 'table-footer' });

    const toolbar = search ? h('div', { class: 'table-toolbar' }, search, count) : null;
    this.replaceChildren(
      ...[toolbar].filter(Boolean),
      h(
        'div',
        // Focusable so keyboard users can scroll a wide table (WCAG 2.1.1).
        {
          class: 'table-scroll',
          tabindex: '0',
          role: 'region',
          'aria-label': captionKey ? t(captionKey) : null,
        },
        h(
          'table',
          { class: 'table' },
          captionKey ? h('caption', { class: 'visually-hidden' }, t(captionKey)) : null,
          thead,
          tbody,
        ),
      ),
      footer,
    );
    this.#parts = { thead, tbody, footer, count };
    this.#update();
  }

  #update() {
    if (!this.#parts) return;
    this.#renderHead();
    this.#renderBody();
  }

  #renderHead() {
    const cells = this.#columns.map((col) => {
      const label = col.labelKey ? t(col.labelKey) : (col.label ?? col.key);
      const sorted = this.#sortKey === col.key;
      return h(
        'th',
        {
          scope: 'col',
          'aria-sort': col.sortable ? (sorted ? this.#sortDir : 'none') : null,
          dataset: { align: col.align ?? '' },
        },
        col.sortable
          ? h(
              'button',
              {
                type: 'button',
                class: 'sort-btn',
                'aria-label': t('table.sort_by', { column: label }),
                onClick: () => this.#toggleSort(col.key),
              },
              label,
              icon('sort'),
            )
          : label,
      );
    });
    this.#parts.thead.replaceChildren(h('tr', {}, cells));
  }

  #toggleSort(key) {
    if (this.#sortKey === key)
      this.#sortDir = this.#sortDir === 'ascending' ? 'descending' : 'ascending';
    else [this.#sortKey, this.#sortDir] = [key, 'ascending'];
    this.#update();
  }

  #fullRow(content) {
    return h('tr', {}, h('td', { colspan: this.#columns.length || 1 }, content));
  }

  #renderBody() {
    const { tbody, footer, count } = this.#parts;
    footer.replaceChildren();
    count.textContent = '';

    if (this.#state === 'loading') {
      tbody.setAttribute('aria-busy', 'true');
      tbody.replaceChildren(
        ...Array.from({ length: Math.min(this.pageSize, 5) }, () =>
          h(
            'tr',
            {},
            this.#columns.map(() => h('td', {}, h('span', { class: 'skeleton' }))),
          ),
        ),
      );
      return;
    }
    tbody.removeAttribute('aria-busy');

    if (this.#state === 'error') {
      tbody.replaceChildren(
        this.#fullRow(
          h(
            'div',
            { class: 'empty-state' },
            t('table.error'),
            h(
              'button',
              {
                type: 'button',
                class: 'btn btn-secondary btn-sm',
                onClick: () => this.dispatchEvent(new CustomEvent('retry')),
              },
              t('common.retry'),
            ),
          ),
        ),
      );
      return;
    }

    const rows = this.#visibleRows();
    count.textContent = t('table.rows', { count: rows.length });
    if (!rows.length) {
      const empty = t(this.getAttribute('empty-key') ?? 'table.empty');
      tbody.replaceChildren(this.#fullRow(h('div', { class: 'empty-state' }, empty)));
      return;
    }

    const pages = Math.max(1, Math.ceil(rows.length / this.pageSize));
    this.#page = Math.min(this.#page, pages);
    const start = (this.#page - 1) * this.pageSize;
    const clickable = this.hasAttribute('row-clickable');

    tbody.replaceChildren(
      ...rows.slice(start, start + this.pageSize).map((row) => {
        const select = () =>
          this.dispatchEvent(new CustomEvent('row-select', { detail: row, bubbles: true }));
        return h(
          'tr',
          {
            dataset: clickable ? { clickable: '' } : undefined,
            tabindex: clickable ? 0 : null,
            onClick: clickable ? select : null,
            onKeydown: clickable
              ? (e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    select();
                  }
                }
              : null,
          },
          this.#columns.map((col) => {
            const content = col.render ? col.render(row) : (row[col.key] ?? '—');
            return h('td', { dataset: { align: col.align ?? '' } }, content);
          }),
        );
      }),
    );

    if (pages > 1) {
      const go = (delta) => {
        this.#page += delta;
        this.#renderBody();
      };
      footer.replaceChildren(
        h('span', {}, t('table.page_of', { page: this.#page, pages })),
        h(
          'div',
          { class: 'row' },
          h(
            'button',
            {
              type: 'button',
              class: 'btn btn-secondary btn-sm',
              disabled: this.#page <= 1,
              onClick: () => go(-1),
            },
            icon('chevron-start', { flip: true }),
            t('table.prev'),
          ),
          h(
            'button',
            {
              type: 'button',
              class: 'btn btn-secondary btn-sm',
              disabled: this.#page >= pages,
              onClick: () => go(1),
            },
            t('table.next'),
            icon('chevron-end', { flip: true }),
          ),
        ),
      );
    }
  }
}

define('data-table', DataTable);
