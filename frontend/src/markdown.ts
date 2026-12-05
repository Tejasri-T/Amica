import { clearChildren, el, isSafeHttpUrl } from './dom';

const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const FENCE_RE = /^([ \t]*)(`{3,}|~{3,})(.*)$/;
const HR_RE = /^[ \t]*(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$/;
const BLOCKQUOTE_RE = /^[ \t]*>(?: ?(.*))?$/;
const UL_ITEM_RE = /^([ \t]*)([-*+])[ \t]+(.*)$/;
const OL_ITEM_RE = /^([ \t]*)(\d+)[.)][ \t]+(.*)$/;
const TABLE_SEP_RE = /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/;

interface ListFrame {
  listEl: HTMLOListElement | HTMLUListElement;
  lastLi: HTMLLIElement | null;
  type: 'ul' | 'ol';
  indent: number;
}

function measureIndent(whitespace: string): number {
  let width = 0;
  for (const ch of whitespace) {
    width += ch === '\t' ? 2 : 1;
  }
  return width;
}

function isWordChar(ch: string | undefined): boolean {
  return ch !== undefined && /[A-Za-z0-9]/.test(ch);
}

function isAsciiPunctuation(ch: string | undefined): boolean {
  return ch !== undefined && /[!"#$%&'()*+,\-./:;<=>?@[\\\]^_`{|}~]/.test(ch);
}

function findMatchingDelimiter(
  text: string,
  from: number,
  marker: string,
  wordBoundaryOnly: boolean
): number {
  const len = marker.length;
  let i = from;
  while (i <= text.length - len) {
    if (text[i] === '\\' && i + 1 < text.length) {
      i += 2;
      continue;
    }
    if (text[i] === '`') {
      let tickLen = 0;
      while (i + tickLen < text.length && text[i + tickLen] === '`') tickLen++;
      const closeTick = text.indexOf('`'.repeat(tickLen), i + tickLen);
      if (closeTick !== -1) {
        i = closeTick + tickLen;
        continue;
      }
    }
    if (text.startsWith(marker, i)) {
      const prev = i > 0 ? text[i - 1] : undefined;
      const next = i + len < text.length ? text[i + len] : undefined;
      if (prev !== undefined && !/\s/.test(prev)) {
        if (!wordBoundaryOnly || !isWordChar(next)) {
          return i;
        }
      }
    }
    i++;
  }
  return -1;
}

function findLinkEnd(text: string, labelStart: number): {
  label: string;
  url: string;
  endIndex: number;
} | null {
  let depth = 1;
  let i = labelStart + 1;
  while (i < text.length) {
    const ch = text[i];
    if (ch === '\\' && i + 1 < text.length) {
      i += 2;
      continue;
    }
    if (ch === '[') {
      depth++;
    } else if (ch === ']') {
      depth--;
      if (depth === 0) break;
    }
    i++;
  }
  if (depth !== 0 || text[i + 1] !== '(') return null;

  const label = text.slice(labelStart + 1, i);
  let parenDepth = 1;
  let j = i + 2;
  while (j < text.length) {
    const ch = text[j];
    if (ch === '\\' && j + 1 < text.length) {
      j += 2;
      continue;
    }
    if (ch === '(') {
      parenDepth++;
    } else if (ch === ')') {
      parenDepth--;
      if (parenDepth === 0) {
        const rawTarget = text.slice(i + 2, j).trim();
        const urlPart = rawTarget.replace(/^<(.*)>$/, '$1').split(/\s+/)[0] ?? '';
        return { label, url: urlPart, endIndex: j + 1 };
      }
    }
    j++;
  }
  return null;
}

/** Parse inline Markdown spans safely into DOM nodes inside `parent`. */
export function appendInlineMarkdown(parent: HTMLElement, text: string): void {
  let i = 0;
  let plain = '';

  const flushPlain = (): void => {
    if (plain) {
      parent.appendChild(document.createTextNode(plain));
      plain = '';
    }
  };

  while (i < text.length) {
    const ch = text[i];

    // Escaped punctuation
    if (ch === '\\' && i + 1 < text.length && isAsciiPunctuation(text[i + 1])) {
      plain += text[i + 1];
      i += 2;
      continue;
    }

    // Inline code span (`...` or ``...``)
    if (ch === '`') {
      let tickLen = 0;
      while (i + tickLen < text.length && text[i + tickLen] === '`') tickLen++;
      const marker = '`'.repeat(tickLen);
      const closeIdx = text.indexOf(marker, i + tickLen);
      if (closeIdx !== -1) {
        flushPlain();
        let codeText = text.slice(i + tickLen, closeIdx);
        if (codeText.length >= 2 && codeText.startsWith(' ') && codeText.endsWith(' ') && codeText.trim()) {
          codeText = codeText.slice(1, -1);
        }
        parent.appendChild(el('code', { className: 'md-inline-code', text: codeText }));
        i = closeIdx + tickLen;
        continue;
      }
      plain += marker;
      i += tickLen;
      continue;
    }

    // Markdown link [label](url)
    if (ch === '[') {
      const link = findLinkEnd(text, i);
      if (link && link.url && isSafeHttpUrl(link.url)) {
        flushPlain();
        const anchor = el('a', {
          className: 'md-link',
          attrs: {
            href: link.url,
            target: '_blank',
            rel: 'noopener noreferrer',
          },
        });
        appendInlineMarkdown(anchor, link.label);
        parent.appendChild(anchor);
        i = link.endIndex;
        continue;
      }
    }

    // Strikethrough ~~text~~
    if (text.startsWith('~~', i) && i + 2 < text.length && !/\s/.test(text[i + 2])) {
      const closeIdx = findMatchingDelimiter(text, i + 2, '~~', false);
      if (closeIdx !== -1) {
        flushPlain();
        const del = el('del');
        appendInlineMarkdown(del, text.slice(i + 2, closeIdx));
        parent.appendChild(del);
        i = closeIdx + 2;
        continue;
      }
    }

    // Bold + Italic (***text*** or ___text___)
    if (text.startsWith('***', i) || text.startsWith('___', i)) {
      const marker = text.slice(i, i + 3);
      const isUnderscore = marker === '___';
      const prev = i > 0 ? text[i - 1] : undefined;
      if (
        i + 3 < text.length &&
        !/\s/.test(text[i + 3]) &&
        (!isUnderscore || !isWordChar(prev))
      ) {
        const closeIdx = findMatchingDelimiter(text, i + 3, marker, isUnderscore);
        if (closeIdx !== -1) {
          flushPlain();
          const strong = el('strong');
          const em = el('em');
          appendInlineMarkdown(em, text.slice(i + 3, closeIdx));
          strong.appendChild(em);
          parent.appendChild(strong);
          i = closeIdx + 3;
          continue;
        }
      }
    }

    // Bold (**text** or __text__)
    if (text.startsWith('**', i) || text.startsWith('__', i)) {
      const marker = text.slice(i, i + 2);
      const isUnderscore = marker === '__';
      const prev = i > 0 ? text[i - 1] : undefined;
      if (
        i + 2 < text.length &&
        !/\s/.test(text[i + 2]) &&
        (!isUnderscore || !isWordChar(prev))
      ) {
        const closeIdx = findMatchingDelimiter(text, i + 2, marker, isUnderscore);
        if (closeIdx !== -1) {
          flushPlain();
          const strong = el('strong');
          appendInlineMarkdown(strong, text.slice(i + 2, closeIdx));
          parent.appendChild(strong);
          i = closeIdx + 2;
          continue;
        }
      }
    }

    // Italic (*text* or _text_)
    if (ch === '*' || ch === '_') {
      const isUnderscore = ch === '_';
      const prev = i > 0 ? text[i - 1] : undefined;
      const next = i + 1 < text.length ? text[i + 1] : undefined;
      if (
        next !== undefined &&
        next !== ch &&
        !/\s/.test(next) &&
        (!isUnderscore || !isWordChar(prev))
      ) {
        const closeIdx = findMatchingDelimiter(text, i + 1, ch, isUnderscore);
        if (closeIdx !== -1) {
          flushPlain();
          const em = el('em');
          appendInlineMarkdown(em, text.slice(i + 1, closeIdx));
          parent.appendChild(em);
          i = closeIdx + 1;
          continue;
        }
      }
    }

    plain += ch;
    i++;
  }

  flushPlain();
}

function appendLinesWithBreaks(parent: HTMLElement, lines: string[]): void {
  for (let idx = 0; idx < lines.length; idx++) {
    if (idx > 0) {
      parent.appendChild(document.createElement('br'));
    }
    const cleaned = lines[idx].replace(/(?: {2,}|\\)$/, '');
    appendInlineMarkdown(parent, cleaned);
  }
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let current = '';
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] === '\\' && trimmed[i + 1] === '|') {
      current += '|';
      i++;
    } else if (trimmed[i] === '|') {
      cells.push(current.trim());
      current = '';
    } else {
      current += trimmed[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function parseTableAlignments(sepLine: string): Array<'left' | 'center' | 'right' | null> {
  return splitTableRow(sepLine).map((cell) => {
    const left = cell.startsWith(':');
    const right = cell.endsWith(':');
    if (left && right) return 'center';
    if (right) return 'right';
    if (left) return 'left';
    return null;
  });
}

function isTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false;
  const header = lines[index];
  const sep = lines[index + 1];
  if (!header.includes('|')) return false;
  return TABLE_SEP_RE.test(sep);
}

function isBlockStarter(lines: string[], index: number): boolean {
  const line = lines[index];
  if (!line.trim()) return true;
  if (FENCE_RE.test(line)) return true;
  if (HEADING_RE.test(line)) return true;
  if (HR_RE.test(line)) return true;
  if (BLOCKQUOTE_RE.test(line)) return true;
  if (UL_ITEM_RE.test(line) || OL_ITEM_RE.test(line)) return true;
  if (isTableStart(lines, index)) return true;
  return false;
}

function parseListItemLine(line: string): {
  type: 'ul' | 'ol';
  indent: number;
  start: number;
  text: string;
} | null {
  const ulMatch = UL_ITEM_RE.exec(line);
  if (ulMatch) {
    return {
      type: 'ul',
      indent: measureIndent(ulMatch[1]),
      start: 1,
      text: ulMatch[3],
    };
  }
  const olMatch = OL_ITEM_RE.exec(line);
  if (olMatch) {
    return {
      type: 'ol',
      indent: measureIndent(olMatch[1]),
      start: Number.parseInt(olMatch[2], 10) || 1,
      text: olMatch[3],
    };
  }
  return null;
}

/** Render Markdown text safely into `container` using DOM APIs only. */
export function renderMarkdownInto(container: HTMLElement, rawMarkdown: string): void {
  clearChildren(container);
  if (!rawMarkdown) return;

  const normalized = rawMarkdown.replace(/\r\n?/g, '\n');
  const lines = normalized.split('\n');
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Skip blank lines
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block (``` or ~~~)
    const fenceMatch = FENCE_RE.exec(line);
    if (fenceMatch) {
      const fenceChars = fenceMatch[2];
      const fenceChar = fenceChars[0];
      const fenceLen = fenceChars.length;
      const lang = fenceMatch[3].trim();
      const codeLines: string[] = [];
      i++;
      while (i < lines.length) {
        const closeMatch = FENCE_RE.exec(lines[i]);
        if (
          closeMatch &&
          closeMatch[2][0] === fenceChar &&
          closeMatch[2].length >= fenceLen &&
          !closeMatch[3].trim()
        ) {
          i++;
          break;
        }
        codeLines.push(lines[i]);
        i++;
      }

      const pre = el('pre', { className: 'md-code-block' });
      if (lang) {
        pre.appendChild(el('div', { className: 'md-code-lang', text: lang }));
      }
      const codeEl = el('code', { text: codeLines.join('\n') });
      pre.appendChild(codeEl);
      container.appendChild(pre);
      continue;
    }

    // Horizontal rule
    if (HR_RE.test(line)) {
      container.appendChild(el('hr', { className: 'md-hr' }));
      i++;
      continue;
    }

    // ATX Heading (# .. ######)
    const headingMatch = HEADING_RE.exec(line);
    if (headingMatch) {
      const level = Math.min(6, Math.max(1, headingMatch[1].length)) as 1 | 2 | 3 | 4 | 5 | 6;
      const tag = `h${level}` as 'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6';
      const headingEl = el(tag, { className: `md-heading md-h${level}` });
      appendInlineMarkdown(headingEl, headingMatch[2].trim());
      container.appendChild(headingEl);
      i++;
      continue;
    }

    // Blockquote
    if (BLOCKQUOTE_RE.test(line)) {
      const quoteLines: string[] = [];
      while (i < lines.length) {
        const qMatch = BLOCKQUOTE_RE.exec(lines[i]);
        if (!qMatch) break;
        quoteLines.push(qMatch[1] ?? '');
        i++;
      }
      const bq = el('blockquote', { className: 'md-blockquote' });
      renderMarkdownInto(bq, quoteLines.join('\n'));
      container.appendChild(bq);
      continue;
    }

    // Markdown Table
    if (isTableStart(lines, i)) {
      const headerCells = splitTableRow(lines[i]);
      const alignments = parseTableAlignments(lines[i + 1]);
      i += 2;

      const wrap = el('div', { className: 'md-table-wrap' });
      const table = el('table', { className: 'md-table' });
      const thead = el('thead');
      const headRow = el('tr');
      for (let col = 0; col < headerCells.length; col++) {
        const th = el('th');
        const align = alignments[col];
        if (align) th.style.textAlign = align;
        appendInlineMarkdown(th, headerCells[col]);
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      const tbody = el('tbody');
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        if (isTableStart(lines, i)) break;
        const rowCells = splitTableRow(lines[i]);
        const tr = el('tr');
        for (let col = 0; col < headerCells.length; col++) {
          const td = el('td');
          const align = alignments[col];
          if (align) td.style.textAlign = align;
          appendInlineMarkdown(td, rowCells[col] ?? '');
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
        i++;
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      container.appendChild(wrap);
      continue;
    }

    // Ordered / Unordered List (supports nesting & type transitions)
    const firstListItem = parseListItemLine(line);
    if (firstListItem) {
      const createListEl = (type: 'ul' | 'ol', start: number): HTMLOListElement | HTMLUListElement => {
        if (type === 'ol') {
          const ol = el('ol', { className: 'md-list md-ol' });
          if (start !== 1) ol.start = start;
          return ol;
        }
        return el('ul', { className: 'md-list md-ul' });
      };

      const rootList = createListEl(firstListItem.type, firstListItem.start);
      const stack: ListFrame[] = [
        {
          listEl: rootList,
          lastLi: null,
          type: firstListItem.type,
          indent: firstListItem.indent,
        },
      ];
      const topLevelLists: Array<HTMLOListElement | HTMLUListElement> = [rootList];

      while (i < lines.length) {
        // Consume blank lines only if another list item follows immediately
        if (!lines[i].trim()) {
          let peek = i + 1;
          while (peek < lines.length && !lines[peek].trim()) peek++;
          if (peek < lines.length && parseListItemLine(lines[peek])) {
            i = peek;
            continue;
          }
          break;
        }

        const item = parseListItemLine(lines[i]);
        if (!item) break;

        while (stack.length > 1 && item.indent < stack[stack.length - 1].indent) {
          stack.pop();
        }

        let currentFrame = stack[stack.length - 1];
        if (item.indent > currentFrame.indent && currentFrame.lastLi) {
          const nestedList = createListEl(item.type, item.start);
          currentFrame.lastLi.appendChild(nestedList);
          currentFrame = {
            listEl: nestedList,
            lastLi: null,
            type: item.type,
            indent: item.indent,
          };
          stack.push(currentFrame);
        } else if (item.type !== currentFrame.type) {
          const replacementList = createListEl(item.type, item.start);
          if (stack.length === 1) {
            topLevelLists.push(replacementList);
            stack[0] = {
              listEl: replacementList,
              lastLi: null,
              type: item.type,
              indent: item.indent,
            };
          } else {
            const parentLi = stack[stack.length - 2].lastLi;
            if (parentLi) {
              parentLi.appendChild(replacementList);
            } else {
              topLevelLists.push(replacementList);
            }
            stack[stack.length - 1] = {
              listEl: replacementList,
              lastLi: null,
              type: item.type,
              indent: item.indent,
            };
          }
          currentFrame = stack[stack.length - 1];
        }

        const itemLines: string[] = [item.text];
        i++;
        while (i < lines.length && lines[i].trim() && !isBlockStarter(lines, i)) {
          itemLines.push(lines[i].trimStart());
          i++;
        }

        const li = el('li');
        appendLinesWithBreaks(li, itemLines);
        currentFrame.listEl.appendChild(li);
        currentFrame.lastLi = li;
      }

      for (const listEl of topLevelLists) {
        container.appendChild(listEl);
      }
      continue;
    }

    // Paragraph
    const paraLines: string[] = [];
    while (i < lines.length && lines[i].trim() && !isBlockStarter(lines, i)) {
      paraLines.push(lines[i]);
      i++;
    }
    const p = el('p', { className: 'md-p' });
    appendLinesWithBreaks(p, paraLines);
    container.appendChild(p);
  }
}

/** Place the streaming cursor inline at the end of the last text block when possible. */
export function attachStreamingCursor(container: HTMLElement, cursor: HTMLElement): void {
  const last = container.lastElementChild;
  if (!last) {
    container.appendChild(cursor);
    return;
  }

  const tag = last.tagName.toLowerCase();
  if (tag === 'p' || /^h[1-6]$/.test(tag)) {
    last.appendChild(cursor);
    return;
  }

  if (tag === 'ul' || tag === 'ol') {
    const lastLi = last.lastElementChild;
    if (lastLi) {
      const nested = lastLi.lastElementChild;
      if (nested && (nested.tagName.toLowerCase() === 'ul' || nested.tagName.toLowerCase() === 'ol')) {
        attachStreamingCursor(lastLi as HTMLElement, cursor);
        return;
      }
      lastLi.appendChild(cursor);
      return;
    }
  }

  container.appendChild(cursor);
}
