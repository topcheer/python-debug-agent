'use strict';
// Shared page harness for milestone M7 (leader-maintained; every repository holds a byte-identical copy).
//
// A tiny hand-written fake DOM, enough to run the chat page's script inside Node's `vm`:
//   - the page's <body> is parsed into an element tree (ids, classes, raw <style> text)
//   - innerHTML parses on set and serializes on get; textContent concatenates the text nodes
//   - querySelector / querySelectorAll / closest understand "tag", ".class", "#id" and compounds
//   - classList, dataset, style, addEventListener / dispatch, click
//   - fetch is supplied by the test; `fakeStream()` is a controllable SSE body whose pending read
//     rejects with an AbortError when the request's AbortSignal fires
// No third-party package. Node 20 or later.

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const VOID_ELEMENTS = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr']);
const RAW_TEXT_ELEMENTS = new Set(['script', 'style', 'textarea', 'title']);
const NAMED_ENTITIES = {'&lt;': '<', '&gt;': '>', '&amp;': '&', '&quot;': '"', '&#39;': "'", '&apos;': "'", '&nbsp;': '\u00a0'};

function decodeEntities(text) {
  if (text.indexOf('&') < 0) return text;
  return text.replace(/&(lt|gt|amp|quot|apos|nbsp|#39|#x[0-9a-fA-F]+|#[0-9]+);/g, (whole, name) => {
    if (NAMED_ENTITIES[whole] !== undefined) return NAMED_ENTITIES[whole];
    if (name[0] !== '#') return whole;
    const code = name[1] === 'x' || name[1] === 'X' ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
    return Number.isFinite(code) ? String.fromCodePoint(code) : whole;
  });
}

function escapeText(text) {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function escapeAttribute(value) {
  return value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

class TextNode {
  constructor(data, raw) {
    this.nodeType = 3;
    this.data = data;
    this.raw = Boolean(raw); // raw text of <style>, <script>: kept verbatim
    this.parentNode = null;
  }
}

class ClassList {
  constructor(element) {
    this.element = element;
  }
  _tokens() {
    return this.element.className.split(/\s+/).filter(Boolean);
  }
  add(...names) {
    const tokens = this._tokens();
    for (const name of names) if (!tokens.includes(name)) tokens.push(name);
    this.element.className = tokens.join(' ');
  }
  remove(...names) {
    this.element.className = this._tokens().filter((t) => !names.includes(t)).join(' ');
  }
  contains(name) {
    return this._tokens().includes(name);
  }
  toggle(name, force) {
    const has = this.contains(name);
    const want = force === undefined ? !has : Boolean(force);
    if (want) this.add(name); else this.remove(name);
    return want;
  }
}

class Element {
  constructor(tagName, document) {
    this.nodeType = 1;
    this.ownerDocument = document;
    this.tagName = tagName.toUpperCase();
    this.attributes = Object.create(null);
    this.childNodes = [];
    this.style = {};
    this.dataset = {};
    this.disabled = false;
    this.value = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 600;
    this.parentNode = null;
    this._listeners = Object.create(null);
    this._classList = new ClassList(this);
  }
  get classList() {
    return this._classList;
  }
  get className() {
    return this.attributes.class || '';
  }
  set className(value) {
    this.attributes.class = String(value);
  }
  get id() {
    return this.attributes.id || '';
  }
  set id(value) {
    this.attributes.id = String(value);
  }
  // ARIA reflection, as browsers have it: element.ariaLabel mirrors the aria-label attribute.
  get ariaLabel() {
    return this.attributes['aria-label'] === undefined ? null : this.attributes['aria-label'];
  }
  set ariaLabel(value) {
    if (value === null || value === undefined) this.removeAttribute('aria-label');
    else this.setAttribute('aria-label', value);
  }
  setAttribute(name, value) {
    name = String(name).toLowerCase();
    this.attributes[name] = String(value);
    if (name.startsWith('data-')) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[key] = String(value);
    }
  }
  getAttribute(name) {
    name = String(name).toLowerCase();
    if (name === 'class') return this.className;
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : (this.dataset[name] !== undefined ? this.dataset[name] : null);
  }
  hasAttribute(name) {
    return this.getAttribute(name) !== null;
  }
  removeAttribute(name) {
    delete this.attributes[String(name).toLowerCase()];
  }
  get textContent() {
    return this.childNodes.map((child) => (child.nodeType === 3 ? child.data : child.textContent)).join('');
  }
  set textContent(value) {
    this._clear();
    if (value !== '' && value !== null && value !== undefined) this.appendChild(new TextNode(String(value)));
  }
  get innerHTML() {
    return this.childNodes.map(serializeNode).join('');
  }
  set innerHTML(html) {
    this._clear();
    const fragment = parseFragment(String(html), this.ownerDocument);
    for (const child of fragment.childNodes.slice()) this.appendChild(child);
  }
  _clear() {
    for (const child of this.childNodes) child.parentNode = null;
    this.childNodes = [];
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  removeChild(child) {
    const index = this.childNodes.indexOf(child);
    if (index >= 0) this.childNodes.splice(index, 1);
    child.parentNode = null;
    return child;
  }
  contains(node) {
    for (let n = node; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  addEventListener(type, listener) {
    (this._listeners[type] || (this._listeners[type] = [])).push(listener);
  }
  removeEventListener(type, listener) {
    this._listeners[type] = (this._listeners[type] || []).filter((l) => l !== listener);
  }
  dispatchEvent(type, init) {
    const event = Object.assign({
      type,
      target: this,
      currentTarget: this,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() {},
    }, init || {});
    for (const listener of (this._listeners[type] || []).slice()) listener.call(this, event);
    return event;
  }
  click() {
    if (this.disabled) return;
    return this.dispatchEvent('click', {});
  }
  focus() {}
  blur() {}
  scrollIntoView() {}
  scrollTo() {}
  getBoundingClientRect() {
    return {top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0};
  }
  matches(selector) {
    return matchesSelector(this, selector);
  }
  closest(selector) {
    for (let node = this; node && node.nodeType === 1; node = node.parentNode) if (matchesSelector(node, selector)) return node;
    return null;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 1) {
          if (matchesSelector(child, selector)) out.push(child);
          if (!RAW_TEXT_ELEMENTS.has(child.tagName.toLowerCase())) walk(child);
        }
      }
    };
    walk(this);
    return out;
  }
}

function matchesCompound(element, compound) {
  const match = /^([a-zA-Z][\w-]*)?((?:[.#][\w-]+)*)$/.exec(compound);
  if (!match) throw new Error('unsupported selector in the page harness: ' + compound);
  if (match[1] && element.tagName !== match[1].toUpperCase()) return false;
  const parts = match[2].match(/[.#][\w-]+/g) || [];
  const classes = element.className.split(/\s+/);
  for (const part of parts) {
    if (part[0] === '.') {
      if (!classes.includes(part.slice(1))) return false;
    } else if (element.id !== part.slice(1)) return false;
  }
  return true;
}

// Understands compounds joined by " ", ">" , "+" and "~", for example "#chat-messages pre code".
function matchesSelector(element, selector) {
  const tokens = selector.trim().replace(/\s*([>+~])\s*/g, ' $1 ').split(/\s+/);
  const parts = [];
  let combinator = null;
  for (const token of tokens) {
    if (token === '>' || token === '+' || token === '~') {
      combinator = token;
      continue;
    }
    parts.push({compound: token, combinator});
    combinator = null;
  }
  return matchesSequence(element, parts, parts.length - 1);
}

function matchesSequence(element, parts, index) {
  const part = parts[index];
  if (!matchesCompound(element, part.compound)) return false;
  if (index === 0) return true;
  const previous = parts[index - 1];
  if (previous.combinator === '>') {
    const parent = element.parentNode;
    return Boolean(parent && parent.nodeType === 1 && matchesSequence(parent, parts, index - 1));
  }
  if (previous.combinator === '+' || previous.combinator === '~') {
    const parent = element.parentNode;
    if (!parent) return false;
    const siblings = parent.childNodes;
    const position = siblings.indexOf(element);
    for (let i = position - 1; i >= 0; i--) {
      if (siblings[i].nodeType !== 1) continue;
      if (matchesSequence(siblings[i], parts, index - 1)) return true;
      if (previous.combinator === '+') return false;
    }
    return false;
  }
  for (let node = element.parentNode; node && node.nodeType === 1; node = node.parentNode) {
    if (matchesSequence(node, parts, index - 1)) return true;
  }
  return false;
}

function serializeNode(node) {
  if (node.nodeType === 3) return node.raw ? node.data : escapeText(node.data);
  const tag = node.tagName.toLowerCase();
  let out = '<' + tag;
  for (const name of Object.keys(node.attributes)) out += ' ' + name + '="' + escapeAttribute(node.attributes[name]) + '"';
  out += '>';
  if (VOID_ELEMENTS.has(tag)) return out;
  if (RAW_TEXT_ELEMENTS.has(tag)) return out + node.childNodes.map((c) => c.data).join('') + '</' + tag + '>';
  return out + node.childNodes.map(serializeNode).join('') + '</' + tag + '>';
}

function parseFragment(html, document) {
  const root = new Element('#fragment', document);
  const stack = [root];
  const pushText = (text) => {
    if (text) stack[stack.length - 1].appendChild(new TextNode(decodeEntities(text)));
  };
  let i = 0;
  while (i < html.length) {
    const lt = html.indexOf('<', i);
    if (lt < 0) {
      pushText(html.slice(i));
      break;
    }
    if (lt > i) pushText(html.slice(i, lt));
    if (html.startsWith('<!--', lt)) {
      const end = html.indexOf('-->', lt + 4);
      i = end < 0 ? html.length : end + 3;
      continue;
    }
    if (html.startsWith('<!', lt) || html.startsWith('<?', lt)) {
      const end = html.indexOf('>', lt);
      i = end < 0 ? html.length : end + 1;
      continue;
    }
    if (html.startsWith('</', lt)) {
      const end = html.indexOf('>', lt);
      const name = html.slice(lt + 2, end < 0 ? html.length : end).trim().toLowerCase();
      for (let s = stack.length - 1; s > 0; s--) {
        if (stack[s].tagName === name.toUpperCase()) {
          stack.length = s;
          break;
        }
      }
      i = end < 0 ? html.length : end + 1;
      continue;
    }
    const open = /^<([a-zA-Z][a-zA-Z0-9-]*)/.exec(html.slice(lt));
    if (!open) {
      pushText('<');
      i = lt + 1;
      continue;
    }
    const element = new Element(open[1], document);
    let j = lt + open[0].length;
    let selfClosing = false;
    while (j < html.length) {
      while (j < html.length && /\s/.test(html[j])) j++;
      if (html[j] === '>') {
        j++;
        break;
      }
      if (html[j] === '/' && html[j + 1] === '>') {
        selfClosing = true;
        j += 2;
        break;
      }
      const nameMatch = /^[^\s=/>]+/.exec(html.slice(j));
      if (!nameMatch) {
        j++;
        continue;
      }
      const name = nameMatch[0].toLowerCase();
      j += nameMatch[0].length;
      while (j < html.length && /\s/.test(html[j])) j++;
      let value = '';
      if (html[j] === '=') {
        j++;
        while (j < html.length && /\s/.test(html[j])) j++;
        if (html[j] === '"' || html[j] === "'") {
          const quote = html[j];
          const end = html.indexOf(quote, j + 1);
          value = html.slice(j + 1, end < 0 ? html.length : end);
          j = end < 0 ? html.length : end + 1;
        } else {
          const valueMatch = /^[^\s>]+/.exec(html.slice(j));
          value = valueMatch ? valueMatch[0] : '';
          j += value.length;
        }
      }
      element.setAttribute(name, decodeEntities(value));
    }
    stack[stack.length - 1].appendChild(element);
    const tag = open[1].toLowerCase();
    if (RAW_TEXT_ELEMENTS.has(tag)) {
      const close = new RegExp('</' + tag + '\\s*>', 'i').exec(html.slice(j));
      const raw = close ? html.slice(j, j + close.index) : html.slice(j);
      j += close ? close.index + close[0].length : raw.length;
      element.appendChild(new TextNode(raw, true));
      i = j;
      continue;
    }
    i = j;
    if (!selfClosing && !VOID_ELEMENTS.has(tag)) stack.push(element);
  }
  return root;
}

/** Splits a rendered page into the page script and the rest. */
function splitPage(html) {
  const scripts = [];
  const rest = html.replace(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi, (whole, attrs, body) => {
    if (!/\bsrc=|\btype=/i.test(attrs)) scripts.push(body);
    return '';
  });
  if (scripts.length === 0) throw new Error('the page has no inline script');
  return {script: scripts[scripts.length - 1], html: rest};
}

/**
 * Loads the page: parses the body, runs the page script in a fresh context and returns handles.
 * options.fetch: the fetch implementation the page will call (default: rejects).
 */
function loadPage(html, options) {
  const opts = options || {};
  const parts = splitPage(html);
  const bodyMatch = /<body\b[^>]*>([\s\S]*?)<\/body>/i.exec(parts.html);
  if (!bodyMatch) throw new Error('the page has no <body>');
  const document = {
    nodeType: 9,
    _listeners: Object.create(null),
    addEventListener(type, listener) {
      (this._listeners[type] || (this._listeners[type] = [])).push(listener);
    },
    dispatchEvent(type, init) {
      const event = Object.assign({type, target: this, preventDefault() {}}, init || {});
      for (const listener of (this._listeners[type] || []).slice()) listener.call(this, event);
      return event;
    },
    createElement(tag) {
      return new Element(tag, document);
    },
    getElementById(id) {
      const found = document.body.querySelectorAll('#' + id);
      return found.length ? found[0] : null;
    },
    querySelector(selector) {
      return document.body.querySelector(selector);
    },
    querySelectorAll(selector) {
      return document.body.querySelectorAll(selector);
    },
  };
  document.body = new Element('body', document);
  const parsed = parseFragment(bodyMatch[1], document);
  for (const child of parsed.childNodes.slice()) document.body.appendChild(child);

  const clipboardCalls = [];
  const location = Object.assign({pathname: '/agent', search: '', hash: '', href: 'http://localhost:8080/agent'}, opts.location || {});
  const visualViewport = Object.assign({_listeners: Object.create(null),
    addEventListener(type, listener) {
      (this._listeners[type] || (this._listeners[type] = [])).push(listener);
    },
    dispatchEvent(type, init) {
      for (const listener of (this._listeners[type] || []).slice()) listener.call(this, Object.assign({type}, init || {}));
    }}, opts.visualViewport || {});

  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    TextDecoder,
    TextEncoder,
    URLSearchParams,
    AbortController,
    DOMException,
    performance,
    queueMicrotask,
    requestAnimationFrame: (callback) => setTimeout(callback, 0),
    cancelAnimationFrame: clearTimeout,
    matchMedia: () => ({matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}}),
    document,
    location,
    navigator: {clipboard: {writeText(text) { clipboardCalls.push(text); return Promise.resolve(); }},
      userAgent: 'page-harness'},
    confirm: () => false,
    alert: () => {},
    visualViewport,
    fetch: function fetchImpl() {
      return (opts.fetch || (() => Promise.reject(new TypeError('fetch is not configured in the test'))))(...arguments);
    },
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;
  // window-level events (the page may listen for keydown on window or on document)
  sandbox._listeners = Object.create(null);
  sandbox.addEventListener = function addEventListener(type, listener) {
    (this._listeners[type] || (this._listeners[type] = [])).push(listener);
  };
  sandbox.dispatchEvent = function dispatchEvent(type, init) {
    const event = Object.assign({type, target: this, preventDefault() {}}, init || {});
    for (const listener of (this._listeners[type] || []).slice()) listener.call(this, event);
    return event;
  };
  vm.createContext(sandbox);
  vm.runInContext(parts.script, sandbox, {filename: 'chat-page-script.js'});

  return {
    page: sandbox,
    document,
    location,
    visualViewport,
    clipboardCalls,
    body: document.body,
    sendBtn: document.getElementById('send'),
    input: document.getElementById('input'),
    chatMessages: document.getElementById('chat-messages'),
    chatContainer: document.getElementById('chat-container'),
  };
}

/** The page path: PAGE_HTML, or page.html next to this file. */
function defaultPagePath() {
  return process.env.PAGE_HTML || path.join(__dirname, 'page.html');
}

/** A controllable SSE response body. */
function fakeStream() {
  const encoder = new TextEncoder();
  const stream = {frames: [], pending: [], ended: false, failure: null, signal: null, delivered: 0};
  const reader = {
    read() {
      if (stream.failure) return Promise.reject(stream.failure);
      if (stream.frames.length) {
        stream.delivered++;
        return Promise.resolve({done: false, value: stream.frames.shift()});
      }
      if (stream.ended) return Promise.resolve({done: true});
      return new Promise((resolve, reject) => stream.pending.push({resolve, reject}));
    },
    cancel() {
      return Promise.resolve();
    },
  };
  stream.response = () => ({ok: true, status: 200, body: {getReader: () => reader}});
  stream.push = (text) => {
    const bytes = encoder.encode(text);
    const waiter = stream.pending.shift();
    if (waiter) {
      stream.delivered++;
      waiter.resolve({done: false, value: bytes});
    } else {
      stream.frames.push(bytes);
    }
  };
  stream.end = () => {
    stream.ended = true;
    for (const waiter of stream.pending.splice(0)) waiter.resolve({done: true});
  };
  stream.fail = (error) => {
    stream.failure = error;
    for (const waiter of stream.pending.splice(0)) waiter.reject(error);
  };
  // A real fetch body rejects its pending read with an AbortError once the signal fires.
  stream.bindSignal = (signal) => {
    stream.signal = signal;
    if (signal) signal.addEventListener('abort', () => stream.fail(new DOMException('The operation was aborted.', 'AbortError')));
  };
  return stream;
}

function sseFrame(event, data) {
  return 'event: ' + event + '\ndata: ' + data + '\n\n';
}

function contentFrame(text) {
  return sseFrame('content', JSON.stringify(text));
}

/** Resolves when `condition` returns a truthy value; rejects after `timeout` ms. */
async function waitFor(condition, timeout) {
  const limit = Date.now() + (timeout || 2000);
  for (;;) {
    const value = condition();
    if (value) return value;
    if (Date.now() > limit) throw new Error('waitFor timed out');
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

function readPage(file) {
  return fs.readFileSync(file || defaultPagePath(), 'utf8');
}

function textOf(root, selector) {
  return root.querySelectorAll(selector).map((node) => node.textContent.trim());
}

function dataState(button) {
  const fromAttribute = button.getAttribute('data-state');
  return fromAttribute === null || fromAttribute === undefined ? button.dataset.state : fromAttribute;
}

module.exports = {
  loadPage,
  fakeStream,
  sseFrame,
  contentFrame,
  waitFor,
  readPage,
  defaultPagePath,
  textOf,
  dataState,
  Element,
  TextNode,
  parseFragment,
  serializeNode,
  decodeEntities,
  escapeText,
};
