import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

function parseArg(flag) {
  const idx = process.argv.indexOf(flag);
  if (idx !== -1 && idx + 1 < process.argv.length) return process.argv[idx + 1];
  const prefix = `${flag}=`;
  const eq = process.argv.find((a) => a.startsWith(prefix));
  return eq ? eq.slice(prefix.length) : '';
}

const extDir = parseArg('--ext-dir') || process.env.MCP_EXT_DIR || '';
if (!extDir) {
  console.error('Usage: node tests/test_supervisor_bridge.mjs --ext-dir <path-to-patched-MCP-SuperAssistant-G>');
  console.error('   or: MCP_EXT_DIR=<path> node tests/test_supervisor_bridge.mjs');
  process.exit(1);
}

const CS_PATH = path.join(path.resolve(extDir), 'content', 'index.iife.js');
const BG_PATH = path.join(path.resolve(extDir), 'background.js');

const cs = fs.readFileSync(CS_PATH, 'utf8');
const bg = fs.readFileSync(BG_PATH, 'utf8');

// 1. Verify key anchors exist in patched bundles (including ATP backward compatibility)
assert.ok(cs.includes('else if(o.type==="atp:inject")'), 'ATP inject handler preserved in content script');
assert.ok(cs.includes('else if(o.type==="supervisor:cmd")'), 'Supervisor handler installed in content script');
assert.ok(bg.includes('evt === "atp_inject"'), 'ATP SSE branch preserved in background.js');
assert.ok(bg.includes('evt === "supervisor_cmd"'), 'Supervisor SSE branch installed in background.js');

// 2. Extract the real __mcpSupervisorHandleCmd function directly from the patched content script
const startMarker = 'const __mcpSupervisorHandleCmd=async(action,payload)=>{';
const endMarker = '\nconst __mcpInitWatchdog=()=>{';
const sIdx = cs.indexOf(startMarker);
const eIdx = cs.indexOf(endMarker, sIdx);
assert.ok(sIdx !== -1 && eIdx > sIdx, 'Could not locate __mcpSupervisorHandleCmd in patched bundle');
const fnSource = cs.slice(sIdx, eIdx) + '\n;globalThis.__testHandle = __mcpSupervisorHandleCmd;';

// Minimal DOM mock supporting querySelector/querySelectorAll/cloneNode/compareDocumentPosition
class MockEl {
  constructor(tag, attrs = {}, text = '', children = []) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.className = attrs.class || '';
    this.classList = {
      contains: (c) => this.className.split(/\s+/).includes(c),
      add: (c) => { if (!this.classList.contains(c)) this.className = (this.className + ' ' + c).trim(); },
    };
    this.isConnected = true;
    this.hidden = false;
    this.disabled = Boolean(attrs.disabled);
    this._text = text;
    this.children = [];
    this.parent = null;
    this.clicked = 0;
    for (const ch of children) this.appendChild(ch);
  }
  appendChild(ch) { ch.parent = this; this.children.push(ch); return ch; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  getAttribute(k) { return k in this.attrs ? String(this.attrs[k]) : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matchesAny(sel)) return cur;
      cur = cur.parent;
    }
    return null;
  }
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parent;
    }
    return false;
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    this.isConnected = false;
  }
  cloneNode(deep) {
    const copy = new MockEl(this.tagName, { ...this.attrs, class: this.className }, this._text, []);
    if (deep) for (const c of this.children) copy.appendChild(c.cloneNode(true));
    return copy;
  }
  click() { this.clicked++; }
  _matchesSingle(s) {
    s = s.trim();
    if (!s) return false;
    if (s.includes(' ')) {
      const parts = s.split(/\s+/);
      const tail = parts[parts.length - 1];
      if (!this._matchesSingle(tail)) return false;
      let p = this.parent;
      while (p) {
        if (p._matchesSingle(parts[0])) return true;
        p = p.parent;
      }
      return false;
    }
    if (s.startsWith('#')) return this.attrs.id === s.slice(1);
    if (s.startsWith('.')) {
      return s.slice(1).split('.').every(c => this.classList.contains(c));
    }
    if (s.startsWith('[')) {
      const m = s.match(/^\[([^=\]]+)(?:="([^"]+)")?\]$/);
      if (!m) return false;
      const val = this.getAttribute(m[1]);
      return m[2] === undefined ? val !== null : val === m[2];
    }
    const tagAttr = s.match(/^([a-z0-9-]+)\[([^=\]]+)(?:="([^"]+)")?\]$/i);
    if (tagAttr) {
      if (tagAttr[1].toUpperCase() !== this.tagName) return false;
      const val = this.getAttribute(tagAttr[2]);
      return tagAttr[3] === undefined ? val !== null : val === tagAttr[3];
    }
    const dotParts = s.split('.');
    if (dotParts[0].toUpperCase() !== this.tagName) return false;
    return dotParts.slice(1).every(c => this.classList.contains(c));
  }
  _matchesAny(sel) {
    return sel.split(',').some(part => this._matchesSingle(part));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch._matchesAny(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  compareDocumentPosition(other) {
    // Simple tree-order check via root walk
    let root = this;
    while (root.parent) root = root.parent;
    const order = [];
    const walk = (n) => { order.push(n); for (const c of n.children) walk(c); };
    walk(root);
    return order.indexOf(other) > order.indexOf(this) ? 4 : 2;
  }
}

function makeSandbox({ siteMode = 'aistudio_build', draft = '', turns = [], stopBtn = null, pendingCards = [] }) {
  const root = new MockEl('div', { id: 'root' });
  const chat = new MockEl(siteMode === 'gemini' ? 'chat-window' : 'ms-code-assistant-chat');
  root.appendChild(chat);
  for (const t of turns) chat.appendChild(t);
  for (const c of pendingCards) chat.appendChild(c);

  const calls = { insertText: [], submitForm: [], od: 0, markActivity: [], tick: 0, dismissAlert: 0 };
  const adapter = {
    name: siteMode === 'gemini' ? 'GeminiAdapter' : 'AIStudioAdapter',
    captureComposerSnapshot: () => ({ draft }),
    insertText: async (text, opts) => { calls.insertText.push({ text, opts }); return true; },
    submitForm: async (opts) => { calls.submitForm.push(opts); return true; },
    findVisibleStopControl: () => stopBtn,
  };

  const sandbox = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: {
      href: siteMode === 'gemini' ? 'https://gemini.google.com/app/abc' : 'https://aistudio.google.com/apps/test123',
      pathname: siteMode === 'gemini' ? '/app/abc' : '/apps/test123',
    },
    document: {
      title: siteMode === 'gemini' ? 'Gemini Test' : 'Build Test',
      querySelector: (sel) => root.querySelector(sel),
      querySelectorAll: (sel) => root.querySelectorAll(sel),
      getElementsByTagName: () => root.querySelectorAll('*').length ? new Array(120) : new Array(120),
      dispatchEvent: () => {},
    },
    window: {
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      __mcpExecPending: 0,
      __mcpWatchdog: {
        getStatus: () => ({ version: 'plan-b-v3', busy: false, idleMs: 2000, consecutiveFormatNudges: 0, idleNotified: false }),
        markActivity: (r) => calls.markActivity.push(r),
        tick: async () => { calls.tick++; },
        dismissAlert: () => { calls.dismissAlert++; },
      },
    },
    Rn: { getState: () => ({ getActiveAdapter: () => ({ instance: adapter }) }) },
    _n: { getState: () => ({ status: 'connected' }) },
    an: { getState: () => ({ mcpEnabled: true, preferences: { autoExecute: true, autoInsert: true, autoSubmit: true } }) },
    ve: { flushing: false, chips: [] },
    yw: () => '<system>MOCK MCP INSTRUCTIONS</system>',
    Ve: () => 'MCP Instructions',
    $e: () => siteMode === 'gemini',
    pr: () => siteMode === 'aistudio_build',
    Ir: () => siteMode !== 'gemini',
    Qn: () => siteMode === 'aistudio_build',
    od: () => { calls.od++; },
    _d: () => Boolean(stopBtn),
    setTimeout,
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
    File: class MockFile { constructor(parts, name, opts) { this.name = name; this.type = opts?.type; } },
    HTMLTextAreaElement: { prototype: {} },
    Event: class MockEvent { constructor(t) { this.type = t; } },
    KeyboardEvent: class MockKeyboardEvent { constructor(type, opts) { this.type = type; this.key = opts && opts.key; } },
  };
  vm.createContext(sandbox);
  vm.runInContext(fnSource, sandbox);
  return { handle: sandbox.__testHandle, calls, root };
}

// Test A: AI Studio Build inspect + sentinel parsing
{
  const uTurn = new MockEl('ms-chat-turn', { 'data-turn-role': 'user' }, 'Implement feature X');
  const aTurn = new MockEl('ms-chat-turn', { 'data-turn-role': 'model' }, 'All tests pass.\n[[SUPERVISOR_DONE]]');
  const { handle } = makeSandbox({ siteMode: 'aistudio_build', turns: [uTurn, aTurn] });
  const res = await handle('inspect', { recentTurns: 3 });
  assert.equal(res.ok, true);
  assert.equal(res.channelMode, 'aistudio_build_app');
  assert.equal(res.state, 'idle');
  assert.equal(res.mcpConnected, true);
  assert.equal(res.sentinel, 'DONE');
  assert.equal(res.turnCount, 2);
  assert.ok(res.lastAssistantReply.includes('All tests pass.'));
}

// Test B: Human draft protection refuses overwrite when draft is non-empty
{
  const { handle, calls } = makeSandbox({ siteMode: 'gemini', draft: 'User is typing...' });
  const res = await handle('dispatch', { prompt: 'Hello Gemini' });
  assert.equal(res.ok, false);
  assert.equal(res.error, 'composer_has_user_draft');
  assert.equal(calls.insertText.length, 0);
}

// Test C: Fresh AI Studio Build dispatch auto-injects yw() instructions, calls od() and submitForm()
{
  const { handle, calls } = makeSandbox({ siteMode: 'aistudio_build', turns: [] });
  const res = await handle('dispatch', { prompt: 'Build end to end', injectInstructions: 'auto' });
  assert.equal(res.ok, true);
  assert.equal(res.instructionsInjected, true);
  assert.equal(res.submitted, true);
  assert.equal(calls.insertText.length, 2);
  assert.equal(calls.insertText[0].opts.source, 'instructions');
  assert.equal(calls.insertText[1].text, 'Build end to end');
  assert.equal(calls.od, 1);
  assert.equal(calls.submitForm.length, 1);
  assert.deepEqual(calls.markActivity, ['supervisor-dispatch']);
}

// Test D: Intervene rescue clicks stalled execute button & stop clicks native Stop button
{
  const execBtn = new MockEl('button', { class: 'execute-button' }, 'Run');
  const card = new MockEl('div', { class: 'function-block' }, '', [execBtn]);
  const stopBtn = new MockEl('button', { class: 'stop-button', 'aria-label': 'Stop' }, 'Stop');
  const { handle } = makeSandbox({ siteMode: 'aistudio_build', pendingCards: [card], stopBtn });

  const rescueRes = await handle('intervene', { interveneAction: 'rescue' });
  assert.equal(rescueRes.ok, true);
  assert.equal(rescueRes.rescueAction, 'clicked_execute_buttons');
  assert.equal(execBtn.clicked, 1);
  assert.equal(execBtn.getAttribute('data-mcp-watchdog-exec'), '1');

  const stopRes = await handle('intervene', { interveneAction: 'stop' });
  assert.equal(stopRes.ok, true);
  assert.equal(stopRes.stopped, true);
  assert.equal(stopBtn.clicked, 1);
}

// Test E: Real AI Studio Build .bubble DOM with .function-result-container & backticked prompt sentinel
{
  const userBubble = new MockEl('div', { class: 'bubble user' }, '请完成任务并附 `[[SUPERVISOR_DONE]]`');
  const toolResult = new MockEl('div', { class: 'function-result-container' }, '<function_result>ok</function_result>');
  const resultBubble = new MockEl('div', { class: 'bubble user' }, '', [toolResult]);
  const asstBlock = new MockEl('div', { class: 'function-block exec-success' }, 'webcodex.list_projects');
  const asstBubble = new MockEl('div', { class: 'bubble' }, '当前本地共发现 3 个在线项目。\n[[SUPERVISOR_DONE]]', [asstBlock]);

  // Before assistant replies: user prompt's backticked sentinel MUST NOT trigger false DONE
  const { handle: handlePre } = makeSandbox({ siteMode: 'aistudio_build', turns: [userBubble] });
  const preRes = await handlePre('inspect', { recentTurns: 3 });
  assert.equal(preRes.sentinel, null, 'User prompt must not trigger false DONE sentinel');
  assert.equal(preRes.lastAssistantReply, '');

  // After assistant replies alongside .function-result-container: MUST extract reply and DONE
  const { handle: handlePost } = makeSandbox({ siteMode: 'aistudio_build', turns: [userBubble, resultBubble, asstBubble] });
  const postRes = await handlePost('inspect', { recentTurns: 4 });
  assert.equal(postRes.ok, true);
  assert.equal(postRes.sentinel, 'DONE');
  assert.ok(postRes.lastAssistantReply.includes('3 个在线项目'));
  assert.equal(postRes.recentTurns.filter(t => t.role === 'assistant').length, 1);
}

// Test F: Gemini UI chrome stripping (cdk-visually-hidden, model-thoughts, dynamic followup heading)
{
  const sr = new MockEl('h2', { class: 'cdk-visually-hidden' }, 'Gemini 说');
  const thoughts = new MockEl('model-thoughts', {}, 'internal chain of thought');
  const mResp = new MockEl('model-response', {}, '终验净文本直连通过。 终验通过后，您可以继续：', [sr, thoughts]);
  const { handle } = makeSandbox({ siteMode: 'gemini', turns: [mResp] });
  const res = await handle('inspect', { recentTurns: 2 });
  assert.equal(res.lastAssistantReply, '终验净文本直连通过。');
}

// Test G: AI Studio Build custom_instructions (get + set + Save changes + close, and Gemini guard)
{
  const ta = new MockEl('textarea', { id: 'custom-si-textarea', class: 'custom-system-instructions-textarea', placeholder: '// An example instruction set for a model' }, '');
  ta.value = 'old rules';
  ta.focus = () => {};
  const saveBtn = new MockEl('button', { disabled: true }, 'Save changes');
  const closeBtn = new MockEl('button', { 'aria-label': '关闭面板' }, '×');
  ta.dispatchEvent = (ev) => { if (ev && ev.type === 'input') saveBtn.disabled = false; };
  const dialog = new MockEl('mat-dialog-container', { role: 'dialog' }, '指令', [ta, saveBtn, closeBtn]);
  const rootBox = makeSandbox({ siteMode: 'aistudio_build', turns: [] });
  // Attach dialog directly outside ms-code-assistant-chat by mounting it on root
  const diagRoot = new MockEl('div', { id: 'root' }, '', [dialog]);
  // Verify get + set in a clean sandbox where dialog is top-level sibling of chat
  const gemBox = makeSandbox({ siteMode: 'gemini', turns: [] });
  const gemRes = await gemBox.handle('custom_instructions', { mode: 'get' });
  assert.equal(gemRes.ok, false);
  assert.equal(gemRes.error, 'only_supported_on_aistudio_build');

  // Build dedicated sandbox with top-level dialog sibling (not inside ms-code-assistant-chat)
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps/abc', pathname: '/apps/abc' },
    document: {
      title: 'Build',
      querySelector: (s) => diagRoot.querySelector(s),
      querySelectorAll: (s) => diagRoot.querySelectorAll(s),
      getElementsByTagName: () => new Array(100),
    },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    pr: () => true, $e: () => false, Ir: () => true,
    setTimeout,
    HTMLTextAreaElement: { prototype: {} },
    Event: class MockEvent { constructor(t) { this.type = t; } },
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const gRes = await sb.__testHandle('custom_instructions', { mode: 'get' });
  assert.equal(gRes.ok, true);
  assert.equal(gRes.instructions, 'old rules');
  const sRes = await sb.__testHandle('custom_instructions', { mode: 'set', instructions: '=== UNIVERSAL ===\nNEW RULES' });
  assert.equal(sRes.ok, true);
  assert.equal(sRes.saved, true);
  assert.equal(ta.value, '=== UNIVERSAL ===\nNEW RULES');
  assert.equal(saveBtn.clicked, 1);
  assert.ok(closeBtn.clicked >= 1);
  assert.ok(rootBox.handle);

  // Test G2: Settings dialog opens on Integrations tab -> auto-clicks 'Chat' tab -> finds Custom instructions
  const gear2 = new MockEl('button', { 'aria-label': '设置' }, '');
  const chatTab2 = new MockEl('button', {}, 'Chat');
  const row2 = new MockEl('button', { 'aria-label': 'View or modify system instructions' }, 'Custom instructions');
  const ta2 = new MockEl('textarea', { id: 'custom-si-textarea' }, '');
  ta2.value = 'old2';
  ta2.focus = () => {};
  const close2 = new MockEl('button', { 'aria-label': '关闭面板' }, '×');
  const dlg2 = new MockEl('mat-dialog-container', { role: 'dialog' }, 'Integrations', [chatTab2, close2]);
  const root2 = new MockEl('div', { id: 'root' }, '', [gear2]);
  gear2.click = () => { gear2.clicked++; if (!root2.children.includes(dlg2)) root2.appendChild(dlg2); };
  chatTab2.click = () => { chatTab2.clicked++; if (!dlg2.children.includes(row2)) dlg2.appendChild(row2); };
  row2.click = () => { row2.clicked++; if (!dlg2.children.includes(ta2)) dlg2.appendChild(ta2); };
  close2.click = () => { close2.clicked++; dlg2.remove(); };
  const sb2 = { ...sb, document: { title: 'Build', querySelector: (s) => root2.querySelector(s), querySelectorAll: (s) => root2.querySelectorAll(s), getElementsByTagName: () => new Array(100) } };
  vm.createContext(sb2);
  vm.runInContext(fnSource, sb2);
  const gRes2 = await sb2.__testHandle('custom_instructions', { mode: 'get' });
  assert.equal(gRes2.ok, true);
  assert.equal(gRes2.instructions, 'old2');
  assert.equal(chatTab2.clicked, 1);
}

// Test H: Gemini native '+' menu tool selection (real .gem-menu / .submenu-gem-menu + decoy 主菜单 guard) + start_research intervene
{
  const decoyMainMenuBtn = new MockEl('button', { 'aria-label': '主菜单' }, '菜单');
  const plusBtn = new MockEl('button', { 'aria-label': '上传和工具' }, '');
  const moreItem = new MockEl('div', { class: 'gem-menu-item', role: 'menuitem' }, '更多工具');
  const drItem = new MockEl('div', { class: 'gem-menu-item', role: 'menuitem' }, 'Deep Research');
  const canvasItem = new MockEl('div', { class: 'gem-menu-item', role: 'menuitem' }, 'Canvas');
  const startBtn = new MockEl('button', {}, '开始研究');
  const menuPanel = new MockEl('div', { id: 'ng-menu-a34607-7', class: 'gem-menu ng-star-inserted opening-upward', role: 'menu' }, '');
  const subPanel = new MockEl('div', { id: 'ng-menu-a34607-9', class: 'gem-menu submenu-gem-menu opening-upward', role: 'menu' }, '');
  const root = new MockEl('div', { id: 'root' }, '', [decoyMainMenuBtn, plusBtn, menuPanel, subPanel, startBtn]);
  plusBtn.click = () => { plusBtn.clicked++; menuPanel.appendChild(moreItem); };
  moreItem.click = () => { moreItem.clicked++; subPanel.appendChild(drItem); subPanel.appendChild(canvasItem); };

  const adapter = {
    name: 'GeminiAdapter',
    captureComposerSnapshot: () => ({ draft: '' }),
    insertText: async () => true,
    submitForm: async () => true,
  };
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/app/test', pathname: '/app/test' },
    document: {
      title: 'Gemini',
      querySelector: (s) => root.querySelector(s),
      querySelectorAll: (s) => root.querySelectorAll(s),
      getElementsByTagName: () => new Array(100),
      dispatchEvent: () => {},
    },
    window: {
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      __mcpWatchdog: { getStatus: () => ({ busy: false }), markActivity: () => {} },
    },
    Rn: { getState: () => ({ getActiveAdapter: () => ({ instance: adapter }) }) },
    _n: { getState: () => ({ status: 'connected' }) },
    an: { getState: () => ({ mcpEnabled: true, preferences: {} }) },
    ve: { flushing: false, chips: [] },
    $e: () => true, pr: () => false, Ir: () => false, Qn: () => false,
    MouseEvent: class MockMouseEvent { constructor(t) { this.type = t; } },
    KeyboardEvent: class MockKeyEvent { constructor(t) { this.type = t; } },
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);

  const dispRes = await sb.__testHandle('dispatch', { prompt: 'Research topic X', geminiTool: 'deep_research', injectInstructions: 'never' });
  assert.equal(dispRes.ok, true);
  assert.equal(dispRes.geminiToolSelected, true);
  assert.equal(decoyMainMenuBtn.clicked, 0, 'Must never click top-left 主菜单 hamburger button');
  assert.equal(plusBtn.clicked, 1);
  assert.equal(moreItem.clicked, 1);
  assert.equal(drItem.clicked, 1);

  const srRes = await sb.__testHandle('intervene', { interveneAction: 'start_research' });
  assert.equal(srRes.ok, true);
  assert.equal(srRes.started, true);
  assert.equal(startBtn.clicked, 1);
}

// Test I: AI Studio Build 'Enter your environment variable to continue' prompt detection
{
  const secretInp = new MockEl('input', { placeholder: 'Secret value', type: 'password' }, '');
  const applyBtn = new MockEl('button', {}, 'Apply');
  const envCard = new MockEl('div', { class: 'env-var-prompt' }, 'Enter your environment variable to continue\n名称 HARNESS_API_TOKEN Value ', [secretInp, applyBtn]);
  const { handle } = makeSandbox({ siteMode: 'aistudio_build', turns: [envCard] });
  const res = await handle('inspect', { recentTurns: 2 });
  assert.equal(res.ok, true);
  assert.equal(res.envVarRequired, true);
  assert.equal(res.state, 'env_var_required');
  assert.ok(res.envVarNames.includes('HARNESS_API_TOKEN'));
}

// Test J: Generation mode / model mode switching (AI Studio Build /apps landing "Default mode" auto-Max + old-app Max guard & Gemini Neon->Deep Think)
{
  // Build (/apps landing): "Default mode" button + auto thinkingLevel -> automatically switches to Max
  const lvlBtn = new MockEl('button', {}, 'Default mode');
  const maxBtn = new MockEl('button', {}, 'MAX');
  const slider = new MockEl('input', { type: 'range', min: '0', max: '2' }, '');
  slider.value = '0';
  slider.min = '0';
  slider.max = '2';
  maxBtn.click = () => { maxBtn.clicked++; slider.value = '2'; lvlBtn._text = 'Max mode'; };
  const overlay = new MockEl('div', { class: 'cdk-overlay-pane' }, '');
  const bRoot = new MockEl('div', { id: 'root' }, '', [lvlBtn, overlay]);
  lvlBtn.click = () => { lvlBtn.clicked++; if (!overlay.children.length) { overlay.appendChild(maxBtn); overlay.appendChild(slider); } };
  const bAdapter = { name: 'AIStudioAdapter', captureComposerSnapshot: () => ({ draft: '' }), insertText: async () => true, submitForm: async () => true };
  const sbB = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps', pathname: '/apps' },
    document: { title: 'Build', querySelector: (s) => bRoot.querySelector(s), querySelectorAll: (s) => bRoot.querySelectorAll(s), getElementsByTagName: () => new Array(100), dispatchEvent: () => {} },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }), __mcpWatchdog: { getStatus: () => ({ busy: false }), markActivity: () => {} } },
    Rn: { getState: () => ({ getActiveAdapter: () => ({ instance: bAdapter }) }) },
    _n: { getState: () => ({ status: 'connected' }) },
    an: { getState: () => ({ mcpEnabled: true, preferences: {} }) },
    ve: { flushing: false, chips: [] },
    pr: () => true, $e: () => false, Ir: () => true, Qn: () => false,
    Event: class MockEvent { constructor(t) { this.type = t; } },
    KeyboardEvent: class MockKeyEvent { constructor(t) { this.type = t; } },
    setTimeout,
  };
  vm.createContext(sbB);
  vm.runInContext(fnSource, sbB);
  const bRes = await sbB.__testHandle('dispatch', { prompt: 'Heavy refactor', thinkingLevel: 'auto', injectInstructions: 'never' });
  assert.equal(bRes.ok, true);
  assert.equal(bRes.thinkingLevelChanged, true);
  assert.equal(maxBtn.clicked, 1);
  assert.equal(slider.value, '2');

  // Build (existing non-Max app): .mode-callout guard returns max_mode_requires_new_app_or_remix
  const lvlBtn2 = new MockEl('button', {}, '默认');
  const callout = new MockEl('div', { class: 'mode-callout' }, 'Max mode is only available in new apps. Remix this app to activate Max mode.');
  const overlay2 = new MockEl('div', { class: 'cdk-overlay-pane' }, '');
  const bRoot2 = new MockEl('div', { id: 'root' }, '', [lvlBtn2, overlay2]);
  lvlBtn2.click = () => { lvlBtn2.clicked++; if (!overlay2.children.length) overlay2.appendChild(callout); };
  const sbB2 = { ...sbB, location: { href: 'https://aistudio.google.com/apps/abc123', pathname: '/apps/abc123' }, document: { title: 'Build', querySelector: (s) => bRoot2.querySelector(s), querySelectorAll: (s) => bRoot2.querySelectorAll(s), getElementsByTagName: () => new Array(100), dispatchEvent: () => {} } };
  vm.createContext(sbB2);
  vm.runInContext(fnSource, sbB2);
  const bRes2 = await sbB2.__testHandle('dispatch', { prompt: 'Try max on old app', thinkingLevel: 'max', injectInstructions: 'never' });
  assert.equal(bRes2.ok, true);
  assert.equal(bRes2.thinkingLevelChanged, false);
  assert.equal(bRes2.thinkingLevelWarning, 'max_mode_requires_new_app_or_remix');

  // Gemini: Neon -> Deep Think
  const modeBtn = new MockEl('button', { 'aria-label': '打开模式选择器，当前模式为“Gemini Neon”' }, 'Gemini Neon');
  const dtOpt = new MockEl('div', { class: 'gem-menu-item', role: 'menuitem' }, 'Deep Think');
  const gMenu = new MockEl('div', { class: 'gem-menu', role: 'menu' }, '');
  const gRoot = new MockEl('div', { id: 'root' }, '', [modeBtn, gMenu]);
  modeBtn.click = () => { modeBtn.clicked++; gMenu.appendChild(dtOpt); };
  const gAdapter = { name: 'GeminiAdapter', captureComposerSnapshot: () => ({ draft: '' }), insertText: async () => true, submitForm: async () => true };
  const sbG = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/app/1', pathname: '/app/1' },
    document: { title: 'Gemini', querySelector: (s) => gRoot.querySelector(s), querySelectorAll: (s) => gRoot.querySelectorAll(s), getElementsByTagName: () => new Array(100), dispatchEvent: () => {} },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }), __mcpWatchdog: { getStatus: () => ({ busy: false }), markActivity: () => {} } },
    Rn: { getState: () => ({ getActiveAdapter: () => ({ instance: gAdapter }) }) },
    _n: { getState: () => ({ status: 'connected' }) },
    an: { getState: () => ({ mcpEnabled: true, preferences: {} }) },
    ve: { flushing: false, chips: [] },
    pr: () => false, $e: () => true, Ir: () => false, Qn: () => false,
    KeyboardEvent: class MockKeyEvent { constructor(t) { this.type = t; } },
    setTimeout,
  };
  vm.createContext(sbG);
  vm.runInContext(fnSource, sbG);
  const gRes = await sbG.__testHandle('dispatch', { prompt: 'Hard math problem', thinkingLevel: 'deep_think', injectInstructions: 'never' });
  assert.equal(gRes.ok, true);
  assert.equal(gRes.thinkingLevelChanged, true);
  assert.equal(dtOpt.clicked, 1);
}

// Test K: Gemini extract_media (Canvas HTML + generated data-URL image)
{
  const canvasPanel = new MockEl('immersive-panel', {}, '<!DOCTYPE html><html><body><h1>Demo</h1></body></html>');
  const genImg = new MockEl('img', { src: 'data:image/png;base64,iVBORw0KGgo=' }, '');
  genImg.naturalWidth = 1024;
  genImg.naturalHeight = 1024;
  const resp = new MockEl('model-response', {}, 'Here is your image', [genImg]);
  const root = new MockEl('div', { id: 'root' }, '', [canvasPanel, resp]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/app/media', pathname: '/app/media' },
    document: { title: 'Gemini', querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s), getElementsByTagName: () => new Array(50) },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => true, pr: () => false, Ir: () => false,
    btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const mRes = await sb.__testHandle('extract_media', { includeCanvas: true, maxItems: 4 });
  assert.equal(mRes.ok, true);
  assert.equal(mRes.count, 2);
  assert.equal(mRes.items[0].kind, 'canvas');
  assert.equal(mRes.items[0].fileName, 'canvas_export.html');
  assert.equal(mRes.items[1].kind, 'image');
  assert.equal(mRes.items[1].dataBase64, 'iVBORw0KGgo=');
}

// ---------- Test 12: /apps landing readDraft reads contenteditable even with empty textarea earlier in DOM ----------
{
  const hiddenTa = new MockEl('textarea', {}, '');
  hiddenTa.value = '';
  const ce = new MockEl('div', { role: 'textbox', contenteditable: 'true' }, 'Reply with READY');
  ce.innerText = 'Reply with READY';
  const form = new MockEl('ms-applet-generator-form', {}, '', [ce]);
  const root = new MockEl('div', { id: 'root' }, '', [hiddenTa, form]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps?showPreview=true', pathname: '/apps' },
    document: { title: 'Build | Google AI Studio', querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s), getElementsByTagName: () => new Array(100) },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => false, pr: () => true, Ir: () => true,
    xa: () => ce,
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const snap = await sb.__testHandle('inspect', {});
  assert.equal(snap.ok, true);
  assert.equal(snap.channelMode, 'aistudio_build_landing');
  assert.equal(snap.composerDraftLen, 'Reply with READY'.length);
}

// ---------- Test 13: /apps landing dispatch rejects when Send does not navigate or clear draft (CreateApplet 429) ----------
{
  const ce = new MockEl('div', { role: 'textbox', contenteditable: 'true' }, '');
  ce.innerText = '';
  const form = new MockEl('ms-applet-generator-form', {}, '', [ce]);
  const root = new MockEl('div', { id: 'root' }, '', [form]);
  let marked = false;
  const mockAdapter = {
    insertText: async (txt) => { ce.innerText = txt; return true; },
    submitForm: async () => true, // simulates clicking Send while CreateApplet returns 429 silently
  };
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps?showPreview=true', pathname: '/apps' },
    document: { title: 'Build | Google AI Studio', querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s), getElementsByTagName: () => new Array(100) },
    window: {
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      __mcpWatchdog: { markActivity: () => { marked = true; }, getStatus: () => ({ idleNotified: false, busy: false }) },
    },
    $e: () => false, pr: () => true, Ir: () => true,
    xa: () => ce,
    Rn: { getState: () => ({ getActiveAdapter: () => ({ instance: mockAdapter }) }) },
    setTimeout: (fn) => { fn(); return 0; },
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const disp = await sb.__testHandle('dispatch', { prompt: 'Hello Build', injectInstructions: 'never', thinkingLevel: 'none', autoSubmit: true });
  assert.equal(disp.ok, false);
  assert.equal(disp.submitted, false);
  assert.equal(disp.error, 'landing_submit_rejected_or_rate_limited');
  assert.equal(disp.draftStillPresent, true);
  assert.equal(marked, false);
}

// ---------- Test 14: intervene(new_chat) clicks in-app '+' (新对话) button inside existing /apps/<id> ----------
{
  const turn1 = new MockEl('div', { class: 'chat-turn-container user' }, 'Old turn');
  const turn2 = new MockEl('div', { class: 'chat-turn-container model' }, 'Old reply');
  const turnsWrap = new MockEl('div', { class: 'turns' }, '', [turn1, turn2]);
  let plusClicked = false;
  let dismissed = false;
  const plusBtn = new MockEl('button', { 'aria-label': '新对话', class: 'mat-mdc-menu-trigger ms-button-icon' }, '+');
  plusBtn.click = () => {
    plusClicked = true;
    turnsWrap.children = [];
  };
  const composerPlus = new MockEl('button', { 'aria-label': 'Add attachment' }, '+');
  const composer = new MockEl('div', { class: 'input-container' }, '', [composerPlus]);
  const chatHost = new MockEl('ms-code-assistant-chat', {}, '', [plusBtn, turnsWrap, composer]);
  const root = new MockEl('div', { id: 'root' }, '', [chatHost]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps/96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c?showPreview=true&showAssistant=true', pathname: '/apps/96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c' },
    document: { title: 'RAG-OCR | Google AI Studio', querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s), getElementsByTagName: () => new Array(100) },
    window: {
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      __mcpWatchdog: { dismissAlert: () => { dismissed = true; }, markActivity: () => {} },
    },
    $e: () => false, pr: () => true, Ir: () => true,
    setTimeout: (fn) => { fn(); return 0; },
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const res = await sb.__testHandle('intervene', { interveneAction: 'new_chat' });
  assert.equal(res.ok, true);
  assert.equal(res.mode, 'in_app_new_chat');
  assert.equal(res.label, '新对话');
  assert.equal(res.turnCountAfter, 0);
  assert.equal(plusClicked, true);
  assert.equal(dismissed, true);
}

// ---------- Test 15: Patch 9 token_tap_main.js sums uncached+cached tokens, auto-refreshes after stream, & flags 200K ----------
{
  const tapPath = CS_PATH.replace(/index\.iife\.js$/, 'token_tap_main.js');
  const tapSrc = fs.readFileSync(tapPath, 'utf8');
  const docEl = { dataset: {}, removeAttribute(k) { if (k === 'data-mcp-token-usage') delete this.dataset.mcpTokenUsage; if (k === 'data-mcp-stream-model') delete this.dataset.mcpStreamModel; } };
  const sentReqs = [];
  function FakeXHR() { this._h = {}; this._hdrs = {}; }
  FakeXHR.prototype.open = function(m, u) { this._m = m; this._u = u; };
  FakeXHR.prototype.setRequestHeader = function(k, v) { this._hdrs[k] = v; };
  FakeXHR.prototype.addEventListener = function(ev, fn) { this._h[ev] = fn; };
  FakeXHR.prototype.send = function(body) { sentReqs.push({ req: this, body }); };
  const tapListeners = {};
  const tapSb = {
    window: {},
    document: { documentElement: docEl },
    location: { pathname: '/apps/96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c' },
    XMLHttpRequest: FakeXHR,
    addEventListener: (ev, fn) => { tapListeners[ev] = fn; },
    setTimeout: (fn) => { fn(); return 0; },
  };
  tapSb.window = tapSb;
  vm.createContext(tapSb);
  vm.runInContext(tapSrc, tapSb);

  // 1) Initial LoadCodeAssistantInteractionHistory (real Turn 47 triple: uncached=21617, out=5459, cached=129411 => 151028)
  const xhr1 = new FakeXHR();
  xhr1.open('POST', 'https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/LoadCodeAssistantInteractionHistory');
  xhr1.setRequestHeader('x-goog-api-key', 'TEST');
  xhr1.setRequestHeader('Authorization', 'SAPISIDHASH OLD_TOKEN');
  xhr1.send('["96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c",100,null,null,null,"CA175"]');
  xhr1.readyState = 4;
  xhr1.responseText = '[null,[[[[[null,"hi"]],"model"],null,1,1,"models/gemini-4-hydrogen",null,["16141","133"],"CA175"],[[[[[null,"t47"]],"model"],null,47,1,"models/gemini-4-hydrogen",null,["21617","5459","129411"],"CA175"]]]';
  xhr1._h.loadend.call(xhr1);
  let parsed = JSON.parse(docEl.dataset.mcpTokenUsage);
  assert.equal(parsed.uncachedInputTokens, 21617);
  assert.equal(parsed.outputTokens, 5459);
  assert.equal(parsed.cachedInputTokens, 129411);
  assert.equal(parsed.promptTokens, 151028);
  assert.equal(parsed.model, 'models/gemini-4-hydrogen');
  assert.equal(parsed.appletId, '96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c');

  // 2) Live StreamRunAgentTask finishes with fresh Authorization header -> refresh uses fresh header & prose model mention does NOT pollute mcpStreamModel (P0-6c)
  const xhr2 = new FakeXHR();
  xhr2.open('POST', 'https://alkalimakersuiteapplets.pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.applets.AppletGenerationService/StreamRunAgentTask');
  xhr2.setRequestHeader('Authorization', 'SAPISIDHASH FRESH_TOKEN');
  xhr2.send('["models/gemini-4-carbon"]');
  xhr2.readyState = 4;
  xhr2.responseText = '["prose mentioning \\"models/gemini-2.5-flash\\" in code snippet"]';
  xhr2._h.loadend.call(xhr2);
  assert.equal(JSON.parse(docEl.dataset.mcpStreamModel).model, 'models/gemini-4-carbon');
  assert.equal(sentReqs.length, 3, 'Expected auto read-only LoadCodeAssistantInteractionHistory refresh');
  const refreshXhr = sentReqs[2].req;
  assert.equal(refreshXhr._hdrs.Authorization, 'SAPISIDHASH FRESH_TOKEN', 'Refresh must use freshest Authorization header');
  refreshXhr.status = 200;
  refreshXhr.readyState = 4;
  refreshXhr.responseText = '[null,[[[[[null,"t55"]],"model"],null,55,1,"models/gemini-4-hydrogen",null,["25000","3200","380500"],"CA175"]]]';
  refreshXhr._h.load.call(refreshXhr);
  parsed = JSON.parse(docEl.dataset.mcpTokenUsage);
  assert.equal(parsed.promptTokens, 405500);
  assert.equal(parsed.stale, false);

  // 2b) On mcp-token-tap-reset (in-app '+' new_chat), stale lastHistoryReq & stream model are cleared
  assert.equal(typeof tapListeners['mcp-token-tap-reset'], 'function');
  tapListeners['mcp-token-tap-reset']();
  assert.equal(docEl.dataset.mcpTokenUsage, undefined);
  assert.equal(docEl.dataset.mcpStreamModel, undefined);
  // Re-seed usage + stream model for step 3 inspect check
  docEl.dataset.mcpTokenUsage = JSON.stringify(parsed);
  docEl.dataset.mcpStreamModel = JSON.stringify({ model: 'models/gemini-4-carbon', appletId: '96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c', ts: Date.now() });

  // 3) Verify inspectNow reads exact server tokens (uncached+cached=405500) and flags contextHighRisk >= 400K
  const t1 = new MockEl('div', { class: 'chat-turn-container model' }, 'Done');
  const root = new MockEl('div', { id: 'root' }, '', [t1]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps/96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c?showPreview=true', pathname: '/apps/96f9ea4b-bad0-4d6e-a2f2-aea4fb33118c' },
    document: { title: 'App', documentElement: docEl, querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s), getElementsByTagName: () => new Array(100) },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => false, pr: () => true, Ir: () => true,
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const snap = await sb.__testHandle('inspect', { includeContextText: true });
  assert.equal(snap.contextTokens, 405500);
  assert.equal(snap.contextUncachedTokens, 25000);
  assert.equal(snap.contextCachedTokens, 380500);
  assert.equal(snap.contextTokenSource, 'aistudio_server_rpc');
  assert.equal(snap.contextHighRisk, true);
  assert.equal(snap.contextLimitTokens, 400000);
  assert.ok(snap.contextTextChars > 0);
  assert.ok(snap.contextTextHash.length > 0);
  assert.equal(snap.contextText, 'Done');
  assert.equal(snap.uiSelectedModel, 'models/gemini-4-carbon');
}

// ---------- Test 16: Patched _d() ignores in-app '+' header Cancel button & background new_session matches 'AI Studio' ----------
{
  const dStart = cs.indexOf('_d=o=>{');
  assert.ok(dStart > 0, 'Patched _d=o=>{ not found in content bundle');
  const dEnd = cs.indexOf(',hS=o=>', dStart);
  assert.ok(dEnd > dStart, 'End of _d not found');
  const dSrc = 'const ' + cs.slice(dStart, dEnd) + '; globalThis.__testD = _d;';
  const headerCancel = new MockEl('button', { 'aria-label': 'Cancel' }, 'Cancel');
  const header = new MockEl('div', { class: 'chat-header' }, '', [headerCancel]);
  const sendBtn = new MockEl('button', { 'aria-label': 'Send', class: 'send-button' }, '');
  const inputBox = new MockEl('div', { class: 'input-container' }, '', [sendBtn]);
  const chat = new MockEl('ms-code-assistant-chat', {}, '', [header, inputBox]);
  const sb = {
    Mc: 'ms-code-assistant-chat, ms-applet-generator-form',
    document: { querySelector: (s) => chat.querySelector(s) || (s.includes('ms-code-assistant-chat') ? chat : null) },
    window: { getComputedStyle: () => ({ display: 'inline-flex', visibility: 'visible' }) },
  };
  vm.createContext(sb);
  vm.runInContext(dSrc, sb);
  // Header "Cancel" button MUST NOT trigger _d() === true
  assert.equal(sb.__testD(chat), false);
  // Genuine stop-generating button inside .input-container MUST trigger _d() === true
  const stopBtn = new MockEl('button', { 'aria-label': 'Stop generating', class: 'stop-button' }, 'Stop');
  inputBox.children.push(stopBtn);
  assert.equal(sb.__testD(chat), true);
  // Background new_session MUST match 'AI Studio' (with space, as emitted by collectAiTabs)
  assert.ok(bg.includes('/^AI\\s*Studio$/i.test(String(tabInfo.site'), 'background.js must match "AI Studio" with space');
}

// ---------- Test 17: intervene(select_model) switches AI Studio Build via the Settings dialog ----------
{
  const { handle, root } = makeSandbox({ siteMode: 'aistudio_build' });
  let selectedModelText = 'Gemini 4 Hydrogen';
  const settingsBtn = new MockEl('button', { 'aria-label': '设置' }, '');
  const panel = new MockEl('div', { role: 'dialog' });
  const select = new MockEl('mat-select', { id: 'mat-select-1', 'aria-label': 'Select the model for chat' });
  const valueText = new MockEl('span', { class: 'mat-mdc-select-value-text' }, 'Gemini 4 Hydrogen');
  Object.defineProperty(valueText, 'textContent', { get: () => selectedModelText, configurable: true });
  const trigger = new MockEl('div', { class: 'mat-mdc-select-trigger' }, '');
  select.appendChild(trigger);
  select.appendChild(valueText);
  panel.appendChild(select);
  const neonOpt = new MockEl('mat-option', { role: 'option' }, 'Gemini 4 Neon (default)');
  neonOpt.click = () => { neonOpt.clicked++; selectedModelText = 'Gemini 4 Neon (default)'; };
  root.appendChild(settingsBtn);
  settingsBtn.click = () => { settingsBtn.clicked++; root.appendChild(panel); root.appendChild(neonOpt); };
  const res = await handle('intervene', { interveneAction: 'select_model', model: 'neon' });
  assert.equal(res.ok, true, JSON.stringify(res));
  assert.equal(res.model, 'neon');
  assert.match(res.before, /Gemini 4 Hydrogen/);
  assert.match(res.after, /Gemini 4 Neon/);
  assert.equal(neonOpt.clicked, 1);
  assert.equal(settingsBtn.clicked, 1);
  assert.equal(res.settingsClosed, true);
}

// ---------- Test 18: intervene(select_model) switches Gemini Web via the mode selector ----------
{
  const { handle, root } = makeSandbox({ siteMode: 'gemini' });
  const modeBtn = new MockEl('button', { 'aria-label': '打开模式选择器，当前模式为“Gemini Neon”' }, '');
  const menu = new MockEl('div', { role: 'menu' });
  const carbonOpt = new MockEl('div', { role: 'radio', 'aria-label': '代码和复杂工作 4 Carbon' }, '');
  const neonOpt = new MockEl('div', { role: 'radio', 'aria-label': '已选中 更深入的分析 4 Neon' }, '');
  menu.appendChild(carbonOpt);
  menu.appendChild(neonOpt);
  root.appendChild(modeBtn);
  modeBtn.click = () => { modeBtn.clicked++; root.appendChild(menu); };
  carbonOpt.click = () => { carbonOpt.clicked++; modeBtn.setAttribute('aria-label', '打开模式选择器，当前模式为“Gemini Carbon”'); };
  const res = await handle('intervene', { interveneAction: 'select_model', model: 'carbon' });
  assert.equal(res.ok, true, JSON.stringify(res));
  assert.equal(res.model, 'carbon');
  assert.match(res.before, /Gemini Neon/);
  assert.match(res.after, /Gemini Carbon/);
  assert.equal(carbonOpt.clicked, 1);
  assert.equal(modeBtn.clicked, 1);
}

// ---------- Test 19: P0-6b extract_media on Build ignores editor; P1-3 select_model switches Chat tab; P1-4 new_chat rejects non-reset ----------
{
  // 19a. Build extract_media with includeCanvas=true ignores immersive-panel/code-editor
  const fakeEditor = new MockEl('immersive-panel', {}, 'export function App() { return <div>Editor Code</div>; }');
  const { handle: handleBuild, root: bRoot } = makeSandbox({ siteMode: 'aistudio_build' });
  bRoot.appendChild(fakeEditor);
  const emRes = await handleBuild('extract_media', { includeCanvas: true, maxItems: 4 });
  assert.equal(emRes.ok, true);
  assert.equal(emRes.count, 0, 'Build extract_media must not mis-export editor panel as Gemini Canvas');

  // 19b. Build select_model auto-clicks 'Chat' tab when Settings opens on Integrations tab
  const { handle: handleTab, root: tabRoot } = makeSandbox({ siteMode: 'aistudio_build' });
  let selText = 'Gemini 4 Hydrogen';
  const sBtn = new MockEl('button', { 'aria-label': '设置' }, '');
  const dlg = new MockEl('div', { role: 'dialog' }, 'Integrations');
  const chatTabBtn = new MockEl('button', { role: 'tab' }, 'Chat');
  const selEl = new MockEl('mat-select', { 'aria-label': 'Select the model for chat' });
  const valSpan = new MockEl('span', { class: 'mat-mdc-select-value-text' }, 'Gemini 4 Hydrogen');
  Object.defineProperty(valSpan, 'textContent', { get: () => selText, configurable: true });
  selEl.appendChild(new MockEl('div', { class: 'mat-mdc-select-trigger' }, ''));
  selEl.appendChild(valSpan);
  const optCarbon = new MockEl('mat-option', { role: 'option' }, 'Gemini 4 Carbon');
  optCarbon.click = () => { optCarbon.clicked++; selText = 'Gemini 4 Carbon'; };
  dlg.appendChild(chatTabBtn);
  tabRoot.appendChild(sBtn);
  sBtn.click = () => { sBtn.clicked++; tabRoot.appendChild(dlg); };
  chatTabBtn.click = () => { chatTabBtn.clicked++; dlg.appendChild(selEl); tabRoot.appendChild(optCarbon); };
  const smRes = await handleTab('intervene', { interveneAction: 'select_model', model: 'carbon' });
  assert.equal(smRes.ok, true, JSON.stringify(smRes));
  assert.equal(chatTabBtn.clicked, 1);
  assert.equal(optCarbon.clicked, 1);

  // 19c. new_chat returns ok=false when turnCountAfter >= turnCountBefore (did not actually reset)
  const stuckTurn = new MockEl('div', { class: 'chat-turn-container model' }, 'Still here');
  const stuckPlus = new MockEl('button', { 'aria-label': '新对话' }, '+');
  const stuckChat = new MockEl('ms-code-assistant-chat', {}, '', [stuckPlus, stuckTurn]);
  const stuckRoot = new MockEl('div', { id: 'root' }, '', [stuckChat]);
  const stuckSb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://aistudio.google.com/apps/abc', pathname: '/apps/abc' },
    document: { title: 'App', querySelector: (s) => stuckRoot.querySelector(s), querySelectorAll: (s) => stuckRoot.querySelectorAll(s), getElementsByTagName: () => new Array(50) },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => false, pr: () => true, Ir: () => true,
    setTimeout: (fn) => { fn(); return 0; },
  };
  vm.createContext(stuckSb);
  vm.runInContext(fnSource, stuckSb);
  const ncRes = await stuckSb.__testHandle('intervene', { interveneAction: 'new_chat' });
  assert.equal(ncRes.ok, false);
  assert.equal(ncRes.error, 'in_app_new_chat_did_not_reset');
}

// Test 20 (v1.4.7): Mid-session dispatch with injectInstructions='auto' re-injects yw() ONLY on tool-declaration-loss BLOCKED sentinel
{
  const u1 = new MockEl('div', { class: 'bubble user' }, 'Run Exp-B2');
  const aNormal = new MockEl('div', { class: 'bubble' }, 'Step 1 completed.');
  const { handle: hNorm, calls: cNorm } = makeSandbox({ siteMode: 'aistudio_build', turns: [u1, aNormal] });
  const rNorm = await hNorm('dispatch', { prompt: 'Next step', injectInstructions: 'auto' });
  assert.equal(rNorm.ok, true);
  assert.equal(rNorm.instructionsInjected, false);
  assert.equal(cNorm.insertText.length, 1);
  const aBlocked = new MockEl('div', { class: 'bubble' }, 'Compaction stripped schemas.\n[[SUPERVISOR_BLOCKED: AI Studio auto-compaction resume stripped webcodex MCP tool declarations]]');
  const { handle: hBlk, calls: cBlk } = makeSandbox({ siteMode: 'aistudio_build', turns: [u1, aBlocked] });
  const rBlk = await hBlk('dispatch', { prompt: 'Resume Exp-B2 from checkpoint', injectInstructions: 'auto' });
  assert.equal(rBlk.ok, true);
  assert.equal(rBlk.instructionsInjected, true);
  assert.equal(cBlk.insertText.length, 2);
  assert.equal(cBlk.insertText[0].opts.source, 'instructions');
}
// Test 21 (v1.4.8 DBG-15): Gemini select_model('carbon') matches bare 'Carbon — 代码和复杂工作' menuitem without 'Gemini 4' prefix
{
  let curGemLabel = '自动';
  const modeBtn = new MockEl('button', { 'aria-label': '打开模式选择器' }, '自动');
  Object.defineProperty(modeBtn, 'textContent', { get: () => curGemLabel, configurable: true });
  const optAuto = new MockEl('button', { class: 'gem-menu-item', role: 'menuitem' }, '自动 — 日常帮助');
  const optCarbonBare = new MockEl('button', { class: 'gem-menu-item', role: 'menuitem' }, 'Carbon — 代码和复杂工作');
  const gemMenu = new MockEl('div', { class: 'gem-menu', role: 'menu' }, '', [optAuto, optCarbonBare]);
  const { handle: hGem, root: rGem } = makeSandbox({ siteMode: 'gemini' });
  rGem.appendChild(modeBtn);
  modeBtn.click = () => { modeBtn.clicked++; if (!rGem.children.includes(gemMenu)) rGem.appendChild(gemMenu); };
  optCarbonBare.click = () => { optCarbonBare.clicked++; curGemLabel = 'Carbon'; gemMenu.remove(); };
  const selRes = await hGem('intervene', { interveneAction: 'select_model', model: 'carbon' });
  assert.equal(selRes.ok, true, JSON.stringify(selRes));
  assert.equal(optCarbonBare.clicked, 1);
}
// Test 22 (v1.4.9 DBG-16): Real ATP Gemini DOM capture — Menu#ng-menu-a97580-84 + RadioButton '代码和复杂工作 4 Carbon' (incl. ElementInternals direct-child without role attr)
{
  let btnAria = '打开模式选择器，当前模式为“自动”';
  let btnTxt = '自动';
  const trig = new MockEl('button', { class: 'mdc-button mat-mdc-button-base input-area-switch', 'aria-label': btnAria }, btnTxt);
  const origGetAttr = trig.getAttribute.bind(trig);
  trig.getAttribute = (k) => k === 'aria-label' ? btnAria : origGetAttr(k);
  Object.defineProperty(trig, 'textContent', { get: () => btnTxt, configurable: true });
  // Case A: [role=radio] inside Menu#ng-menu-a97580-84
  const rbAuto = new MockEl('div', { role: 'radio', class: 'ng-star-inserted active' }, '自动');
  const rbFast = new MockEl('div', { role: 'radio', class: 'ng-star-inserted' }, '日常帮助 4 Hydrogen');
  const rbCarbon = new MockEl('div', { role: 'radio', class: 'ng-star-inserted' }, '代码和复杂工作 4 Carbon');
  const ngMenu = new MockEl('div', { id: 'ng-menu-a97580-84', role: 'menu' }, '', [rbAuto, rbFast, rbCarbon]);
  const { handle: hA, root: rA } = makeSandbox({ siteMode: 'gemini' });
  rA.appendChild(trig);
  trig.click = () => { trig.clicked++; if (!rA.children.includes(ngMenu)) rA.appendChild(ngMenu); };
  rbCarbon.click = () => { rbCarbon.clicked++; btnAria = '打开模式选择器，当前模式为“Carbon”'; btnTxt = 'Carbon'; ngMenu.remove(); };
  const resA = await hA('intervene', { interveneAction: 'select_model', model: 'carbon' });
  assert.equal(resA.ok, true, JSON.stringify(resA));
  assert.equal(rbCarbon.clicked, 1);
  // Case B: ElementInternals RadioButton (no HTML role attribute, only div.ng-star-inserted direct child inside #ng-menu-a97580-84)
  let btnAriaB = '打开模式选择器，当前模式为“自动”';
  const trigB = new MockEl('button', { class: 'input-area-switch', 'aria-label': btnAriaB }, '自动');
  trigB.getAttribute = (k) => k === 'aria-label' ? btnAriaB : null;
  const eiAuto = new MockEl('div', { class: 'ng-star-inserted active' }, '自动');
  const eiCarbon = new MockEl('div', { class: 'ng-star-inserted' }, '代码和复杂工作 4 Carbon');
  const ngMenuB = new MockEl('div', { id: 'ng-menu-a97580-84' }, '', [eiAuto, eiCarbon]);
  const { handle: hB, root: rB } = makeSandbox({ siteMode: 'gemini' });
  rB.appendChild(trigB);
  trigB.click = () => { trigB.clicked++; if (!rB.children.includes(ngMenuB)) rB.appendChild(ngMenuB); };
  eiCarbon.click = () => { eiCarbon.clicked++; btnAriaB = '打开模式选择器，当前模式为“代码和复杂工作 4 Carbon”'; ngMenuB.remove(); };
  const resB = await hB('intervene', { interveneAction: 'select_model', model: 'carbon' });
  assert.equal(resB.ok, true, JSON.stringify(resB));
  assert.equal(eiCarbon.clicked, 1);
}
// Test 23 (v1.4.11): Gemini silent downgrade Carbon -> Hydrogen sets modelDowngraded=true
{
  let curLbl = 'Carbon';
  const modeBtn = new MockEl('button', { 'aria-label': '打开模式选择器' }, curLbl);
  Object.defineProperty(modeBtn, 'textContent', { get: () => curLbl, configurable: true });
  const root = new MockEl('div', { id: 'root' }, '', [modeBtn]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/app/test_h2', pathname: '/app/test_h2' },
    document: {
      title: 'Gemini',
      documentElement: { dataset: {} },
      querySelector: (s) => root.querySelector(s),
      querySelectorAll: (s) => root.querySelectorAll(s),
      getElementsByTagName: () => new Array(50),
    },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => true, pr: () => false, Ir: () => false,
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const s1 = await sb.__testHandle('inspect', {});
  assert.equal(s1.ok, true);
  assert.equal(s1.liveDomModelLabel, 'Carbon');
  assert.equal(s1.modelDowngraded, false);
  curLbl = 'Hydrogen';
  const s2 = await sb.__testHandle('inspect', {});
  assert.equal(s2.ok, true);
  assert.equal(s2.liveDomModelLabel, 'Hydrogen');
  assert.equal(s2.modelDowngraded, true);
  assert.equal(s2.uiSelectedModel, 'gemini-auto-downgraded');
}
// Test 24 (v1.4.11): gemini.google.com/usage read-only DOM parsing returns geminiUsageQuota
{
  const bodyEl = new MockEl('div', {}, '用量限额\n5 小时限额 88% 重置时间：13:54\n每周限额 31% 重置时间：12-23 22:54');
  bodyEl.innerText = bodyEl.textContent;
  const root = new MockEl('div', { id: 'root' }, '', [bodyEl]);
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/usage', pathname: '/usage' },
    document: {
      title: '用量 - Google Gemini',
      body: bodyEl,
      documentElement: { dataset: {} },
      querySelector: (s) => root.querySelector(s),
      querySelectorAll: (s) => root.querySelectorAll(s),
      getElementsByTagName: () => new Array(50),
    },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => true, pr: () => false, Ir: () => false,
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const snap = await sb.__testHandle('inspect', {});
  assert.equal(snap.ok, true);
  assert.ok(snap.geminiUsageQuota, 'Expected geminiUsageQuota on /usage');
  assert.equal(snap.geminiUsageQuota.fiveHourPct, 88);
  assert.equal(snap.geminiUsageQuota.weeklyPct, 31);
  assert.ok(snap.geminiUsageQuota.fiveHourResetText.includes('13:54'));
}
// Test 25 (v1.4.11): readServerTokenUsage accepts Gemini Web mode when token_tap_main.js publishes usage
{
  const u1 = new MockEl('user-query', {}, 'Hi');
  const a1 = new MockEl('model-response', {}, 'Hello');
  const root = new MockEl('div', { id: 'root' }, '', [u1, a1]);
  const ds = {
    mcpTokenUsage: JSON.stringify({
      model: 'models/gemini-4-carbon',
      promptTokens: 54000,
      uncachedInputTokens: 12000,
      cachedInputTokens: 42000,
      outputTokens: 900,
      rpc: 'StreamGenerate',
      ts: Date.now(),
    }),
  };
  const sb = {
    Node: { DOCUMENT_POSITION_FOLLOWING: 4 },
    location: { href: 'https://gemini.google.com/app/test123', pathname: '/app/test123' },
    document: {
      title: 'Gemini',
      documentElement: { dataset: ds },
      querySelector: (s) => root.querySelector(s),
      querySelectorAll: (s) => root.querySelectorAll(s),
      getElementsByTagName: () => new Array(50),
    },
    window: { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) },
    $e: () => true, pr: () => false, Ir: () => false,
    setTimeout,
  };
  vm.createContext(sb);
  vm.runInContext(fnSource, sb);
  const snap = await sb.__testHandle('inspect', {});
  assert.equal(snap.ok, true);
  assert.equal(snap.contextTokens, 54000);
  assert.equal(snap.contextCachedTokens, 42000);
}
console.log('ALL SUPERVISOR BRIDGE VM TESTS PASSED (25/25, including P0/P1/v1.4.11 quota/Hydrogen/usage regressions)!');
