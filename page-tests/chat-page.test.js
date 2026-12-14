'use strict';
// Shared page behavior tests for milestone M7 (leader-maintained; every repository holds a byte-identical copy).
//
//   node --test page-tests/
//
// The rendered page is read from PAGE_HTML, or from page.html next to this file. Every test loads the page
// into the fake DOM from harness.js and drives it the way a browser would. The tests rely only on what
// docs/design/chat-page-spec.md and docs/design/m7-rules.md pin down (button texts, data-state, the Stopped
// notice, the error banner, the function vocabulary), so the same file measures all six pages.

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const {loadPage, fakeStream, sseFrame, contentFrame, waitFor, defaultPagePath, textOf, dataState} = require('./harness.js');

const html = fs.readFileSync(defaultPagePath(), 'utf8');

// `highlight` reference outputs recorded from the Go page, the reference implementation (clause C2.7).
// Recorded by the leader on 2026-12-14 from go-debug-agent commit 348f9c1; the same 13 entries are in
// docs/design/probes/m7/highlight-vectors.json. Each entry is {lang, code, expected}.
const REFERENCE = [
  {lang: "json", code: "{\"name\": \"debug-agent\", \"version\": \"0.14.0\", \"count\": 42, \"ratio\": -1.5, \"ok\": true, \"off\": false, \"none\": null, \"tags\": [\"a\", 1]}", expected: "{<span class=\"tok-k\">\"name\"</span>: <span class=\"tok-s\">\"debug-agent\"</span>, <span class=\"tok-k\">\"version\"</span>: <span class=\"tok-s\">\"0.14.0\"</span>, <span class=\"tok-k\">\"count\"</span>: <span class=\"tok-n\">42</span>, <span class=\"tok-k\">\"ratio\"</span>: <span class=\"tok-n\">-1.5</span>, <span class=\"tok-k\">\"ok\"</span>: <span class=\"tok-k\">true</span>, <span class=\"tok-k\">\"off\"</span>: <span class=\"tok-k\">false</span>, <span class=\"tok-k\">\"none\"</span>: <span class=\"tok-k\">null</span>, <span class=\"tok-k\">\"tags\"</span>: [<span class=\"tok-s\">\"a\"</span>, <span class=\"tok-n\">1</span>]}"},
  {lang: "json", code: "{\"q\": \"<img onerror=x>&'\"}", expected: "{<span class=\"tok-k\">\"q\"</span>: <span class=\"tok-s\">\"&lt;img onerror=x&gt;&amp;'\"</span>}"},
  {lang: "json", code: "{\"\\u540d\": \"\\u5024\", \"ok\": \"\\u2713\"}", expected: "{<span class=\"tok-k\">\"\\u540d\"</span>: <span class=\"tok-s\">\"\\u5024\"</span>, <span class=\"tok-k\">\"ok\"</span>: <span class=\"tok-s\">\"\\u2713\"</span>}"},
  {lang: "json", code: "{\"a\": 1, \"b\": [true, null", expected: "{<span class=\"tok-k\">\"a\"</span>: <span class=\"tok-n\">1</span>, <span class=\"tok-k\">\"b\"</span>: [<span class=\"tok-k\">true</span>, <span class=\"tok-k\">null</span>"},
  {lang: "json", code: "<img onerror=x>", expected: "&lt;img onerror=x&gt;"},
  {lang: "sql", code: "-- find slow requests\nSELECT id, path, ms FROM requests /* top N */\nWHERE ms > 1000 AND path LIKE '/api/%' AND note = 'it''s'\nORDER BY ms DESC;", expected: "<span class=\"tok-c\">-- find slow requests</span>\n<span class=\"tok-k\">SELECT</span> id, path, ms <span class=\"tok-k\">FROM</span> requests <span class=\"tok-c\">/* top N */</span>\n<span class=\"tok-k\">WHERE</span> ms &gt; <span class=\"tok-n\">1000</span> <span class=\"tok-k\">AND</span> path <span class=\"tok-k\">LIKE</span> <span class=\"tok-s\">'/api/%'</span> <span class=\"tok-k\">AND</span> note = <span class=\"tok-s\">'it''s'</span>\n<span class=\"tok-k\">ORDER</span> <span class=\"tok-k\">BY</span> ms <span class=\"tok-k\">DESC</span>;"},
  {lang: "bash", code: "#!/bin/sh\n# list listeners\nDEBUG_PORT=9229 lsof -i :$DEBUG_PORT -n -P | grep LISTEN\nexit 0", expected: "<span class=\"tok-c\">#!/bin/sh</span>\n<span class=\"tok-c\"># list listeners</span>\nDEBUG_PORT=<span class=\"tok-n\">9229</span> lsof -i :$DEBUG_PORT -n -P | grep LISTEN\n<span class=\"tok-k\">exit</span> <span class=\"tok-n\">0</span>"},
  {lang: "sh", code: "echo \"done\" && sleep 1 # wait", expected: "echo <span class=\"tok-s\">\"done\"</span> &amp;&amp; sleep <span class=\"tok-n\">1</span> <span class=\"tok-c\"># wait</span>"},
  {lang: "", code: "2026-12-14T07:55:01.123Z  WARN  [pool-1] retry 3 of 5 failed\n2026-12-14T07:55:02.000Z ERROR [http-1] request failed\njava.lang.RuntimeException: boom\n\tat com.debugagent.tool.Executor.run(Executor.java:88)\n\tat com.debugagent.AgentController.chat(AgentController.java:41)", expected: "<span class=\"tok-t\">2026-12-14T07:55:01.123Z</span>  <span class=\"tok-l\">WARN</span>  [pool-1] retry 3 of 5 failed\n<span class=\"tok-t\">2026-12-14T07:55:02.000Z</span> <span class=\"tok-l\">ERROR</span> [http-1] request failed\njava.lang.RuntimeException: boom\n\t<span class=\"tok-f\">at com.debugagent.tool.Executor.run(Executor.java:88)</span>\n\t<span class=\"tok-f\">at com.debugagent.AgentController.chat(AgentController.java:41)</span>"},
  {lang: "log", code: "line one\r\nERROR line two\r\nWARNING is not a level, WARNINGNESS neither", expected: "line one\r\n<span class=\"tok-l\">ERROR</span> line two\r\nWARNING is not a level, WARNINGNESS neither"},
  {lang: "python", code: "def f():\n    return \"<b>&\"</b>", expected: "def f():\n    return \"&lt;b&gt;&amp;\"&lt;/b&gt;"},
  {lang: "json", code: "", expected: ""},
  {lang: "text", code: "Nothing to highlight here <>&\"", expected: "Nothing to highlight here &lt;&gt;&amp;\""},
];

function open(stream, options) {
  const calls = [];
  const h = loadPage(html, Object.assign({fetch: (url, init) => {
    calls.push({url, init});
    if (stream) stream.bindSignal(init && init.signal);
    return Promise.resolve(stream.response());
  }}, options || {}));
  return {h, calls};
}

// Sends a message, lets one content chunk arrive and returns once the page has consumed it.
async function startSend(h, stream, text) {
  h.input.value = text;
  const finished = h.page.sendMessage();
  await waitFor(() => stream.pending.length === 1);
  stream.push(contentFrame('Hel'));
  await waitFor(() => stream.pending.length === 1 && stream.delivered === 1);
  const agents = h.body.querySelectorAll('.message.agent');
  return {finished, content: agents[agents.length - 1].querySelector('.message-content')};
}

function pressEscape(h) {
  h.page.dispatchEvent('keydown', {key: 'Escape'});
  h.document.dispatchEvent('keydown', {key: 'Escape'});
}

function assertStoppedCleanly(h, calls, noticesBefore) {
  const signal = calls[0].init && calls[0].init.signal;
  assert.ok(signal, 'C1.1: the request carries a signal');
  assert.equal(signal.aborted, true, 'C1.1: the AbortController was aborted');
  const notices = textOf(h.body, '.system-notice');
  assert.equal(notices.length, noticesBefore + 1, 'C1.3: exactly one notice was added');
  assert.equal(notices[notices.length - 1], 'Stopped', 'C1.3: the notice reads Stopped');
  assert.equal(h.body.querySelectorAll('.error-banner').length, 0, 'C1.1: a stop is not shown as an error');
  assert.equal(h.sendBtn.textContent, 'Send', 'U1: the button is back to Send');
  assert.equal(dataState(h.sendBtn), 'idle', 'U2: data-state is idle again');
  assert.equal(h.sendBtn.disabled, false, 'U1: the button is enabled again');
}

function assertGenerating(h) {
  assert.equal(h.sendBtn.textContent, 'Stop', 'U1: while generating the button reads Stop');
  assert.equal(dataState(h.sendBtn), 'generating', 'U2: data-state is generating');
  assert.equal(h.sendBtn.disabled, false, 'C1.2: the stop button stays enabled');
  assert.equal(h.sendBtn.getAttribute('aria-label'), 'Stop generating', 'C1.2: aria-label on the stop button');
}

test('C1.1 C1.2 C1.3 U1 U2: the stop button aborts the request, keeps the partial reply and adds a Stopped notice', async () => {
  const stream = fakeStream();
  const {h, calls} = open(stream);
  const noticesBefore = textOf(h.body, '.system-notice').length;
  const {finished, content} = await startSend(h, stream, 'hello');

  assertGenerating(h);
  assert.equal(h.sendBtn.disabled, false);
  h.sendBtn.click();
  assert.equal(h.sendBtn.textContent, 'Stopping…', 'U1: after the click the button reads Stopping…');
  assert.equal(dataState(h.sendBtn), 'stopping', 'U2: data-state is stopping');
  assert.equal(h.sendBtn.disabled, true, 'U1: the button is disabled while stopping');
  assert.equal((calls[0].init && calls[0].init.signal).aborted, true, 'C1.1: the click aborts right away');

  await finished;
  assertStoppedCleanly(h, calls, noticesBefore);
  assert.ok(content.textContent.includes('Hel'), 'C1.3: the partial reply stays: ' + content.textContent);
  assert.equal(calls.length, 1, 'no second request was made');
});

test('C1.2: the Escape key stops the same way as the button', async () => {
  const stream = fakeStream();
  const {h, calls} = open(stream);
  const noticesBefore = textOf(h.body, '.system-notice').length;
  const {finished, content} = await startSend(h, stream, 'hello');

  assertGenerating(h);
  pressEscape(h);
  assert.equal(h.sendBtn.textContent, 'Stopping…', 'U1: Escape shows Stopping…');
  assert.equal(dataState(h.sendBtn), 'stopping', 'U2: data-state is stopping');
  await finished;
  assertStoppedCleanly(h, calls, noticesBefore);
  assert.ok(content.textContent.includes('Hel'), 'C1.3: the partial reply stays');

  // While idle the key is harmless: no request, no notice.
  const noticesAfter = textOf(h.body, '.system-notice').length;
  pressEscape(h);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(calls.length, 1);
  assert.equal(textOf(h.body, '.system-notice').length, noticesAfter);
  assert.equal(h.sendBtn.textContent, 'Send');
});

test('U1: a real network error shows the error banner, no Stopped notice, and the button comes back', async () => {
  const h = loadPage(html, {fetch: () => Promise.reject(new TypeError('boom'))});
  const noticesBefore = textOf(h.body, '.system-notice').length;
  h.input.value = 'hello';
  await h.page.sendMessage();

  const banners = textOf(h.body, '.error-banner');
  assert.equal(banners.length, 1, 'one error banner');
  assert.ok(banners[0].startsWith('Connection error'), 'the banner names the error: ' + banners[0]);
  assert.ok(banners[0].includes('boom'), 'the banner carries the message: ' + banners[0]);
  assert.equal(textOf(h.body, '.system-notice').length, noticesBefore, 'no Stopped notice for an error');
  assert.equal(h.sendBtn.textContent, 'Send');
  assert.equal(dataState(h.sendBtn), 'idle');
  assert.equal(h.sendBtn.disabled, false);
});

test('C1.5: a normal reply arrives complete, heartbeat comment lines are ignored, and the button comes back', async () => {
  const stream = fakeStream();
  const {h, calls} = open(stream, {location: {pathname: '/agent/', search: '', hash: ''}});
  const noticesBefore = textOf(h.body, '.system-notice').length;
  h.input.value = 'hello';
  const finished = h.page.sendMessage();

  await waitFor(() => stream.pending.length === 1);
  stream.push(': ping\n\n' + contentFrame('Hel'));
  await waitFor(() => stream.pending.length === 1 && stream.delivered === 1);
  stream.push(': ping\n\n' + contentFrame('lo') + sseFrame('done', ''));
  await finished;

  const agents = h.body.querySelectorAll('.message.agent');
  const content = agents[agents.length - 1].querySelector('.message-content');
  assert.equal(content.textContent.trim(), 'Hello', 'both chunks, nothing from the comment lines');
  assert.equal(textOf(h.body, '.system-notice').length, noticesBefore);
  assert.equal(h.body.querySelectorAll('.error-banner').length, 0);
  assert.equal(h.sendBtn.textContent, 'Send');
  assert.equal(dataState(h.sendBtn), 'idle');
  assert.equal(calls[0].url, '/agent/api/chat', 'B1: the request goes to the base path the browser shows');
});

test('C3.3: a visible-viewport resize scrolls the conversation back to the bottom', async () => {
  const stream = fakeStream();
  const {h} = open(stream);
  const {finished} = await startSend(h, stream, 'scroll me');
  const box = h.chatContainer;
  box.scrollHeight = 5000;
  box.scrollTop = 100;
  assert.notEqual(box.scrollTop, box.scrollHeight, 'the conversation starts away from the bottom');

  h.visualViewport.dispatchEvent('resize');

  assert.equal(box.scrollTop, box.scrollHeight, 'C3.3: the conversation is scrolled to the bottom');
  stream.push(contentFrame('lo') + sseFrame('done', ''));
  await finished;
});

test('C2.4 C2.3: after the reply is finalized the code block is highlighted and copy still copies the raw code', async () => {
  const stream = fakeStream();
  const {h} = open(stream);
  const code = '{"a": 1, "b": [true, null]}';
  h.input.value = 'show json';
  const finished = h.page.sendMessage();
  await waitFor(() => stream.pending.length === 1);
  stream.push(contentFrame('Here:\n\n```json\n' + code + '\n```\n') + sseFrame('done', ''));
  await finished;

  const blocks = h.body.querySelectorAll('#chat-messages pre code');
  assert.equal(blocks.length, 1, 'one code block');
  const codeEl = blocks[0];
  assert.equal(codeEl.textContent, code, 'C2.4: the code element holds the raw code');
  assert.ok(codeEl.innerHTML.includes('tok-'), 'C2.3: the finalized block is highlighted: ' + codeEl.innerHTML);
  // Both strings go through the same parse-and-serialize round trip, so entity spellings do not matter.
  const roundTrip = (marked) => {
    const holder = h.document.createElement('div');
    holder.innerHTML = marked;
    return holder.innerHTML;
  };
  assert.equal(roundTrip(codeEl.innerHTML), roundTrip(h.page.highlight(code, 'json')), 'C2.3: the block holds exactly highlight(code, lang)');

  const button = h.body.querySelectorAll('#chat-messages pre button')[0];
  assert.ok(button, 'the code block has its copy button');
  h.page.copyCode(button);
  await waitFor(() => h.clipboardCalls.length === 1);
  assert.equal(h.clipboardCalls[0], code, 'C2.4: copy writes the raw code');
});

test('C2.5: highlight escapes first and adds only the fixed token tags', () => {
  const h = loadPage(html);
  const hostile = '<img onerror=x>';
  const out = h.page.highlight(hostile, 'json');
  assert.ok(out.includes('&lt;img'), 'the tag is escaped: ' + out);
  assert.equal(out.replace(/<[^>]+>/g, ''), h.page.escapeHtml(hostile), 'tags stripped, the escaped original is left');
  for (const tag of out.match(/<[^>]+>/g) || []) {
    assert.match(tag, /^(<span class="tok-[a-z]">|<\/span>)$/, 'only fixed token tags are added: ' + tag);
  }
  for (const lang of ['json', 'sql', 'bash', 'sh', '', 'python']) {
    const sample = '<b>&"x\'</b>';
    const result = h.page.highlight(sample, lang);
    assert.equal(result.replace(/<[^>]+>/g, ''), h.page.escapeHtml(sample), 'lang ' + JSON.stringify(lang) + ' keeps the escaped original');
    assert.equal(result, h.page.highlight(sample, lang), 'lang ' + JSON.stringify(lang) + ' is a pure function');
  }
});

test('C2.7: highlight produces the reference outputs of the Go page', () => {
  const h = loadPage(html);
  for (const sample of REFERENCE) {
    assert.equal(h.page.highlight(sample.code, sample.lang), sample.expected,
      'lang ' + sample.lang + ', code ' + JSON.stringify(sample.code.slice(0, 60)));
  }
});
