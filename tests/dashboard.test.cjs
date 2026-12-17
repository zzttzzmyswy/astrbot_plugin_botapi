// node --test tests/dashboard.test.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync(__dirname + '/../pages/dashboard/app.js', 'utf8');

function page(api = {}) {
  const elements = {};
  const timers = new Set();
  const element = id => elements[id] ??= {
    classList: {add() {}, remove() {}},
    addEventListener(event, fn) { this[event] = fn; },
    insertAdjacentHTML(_, html) { this.innerHTML += html; },
    style: {}, value: '', focus() {}, select() {},
  };
  const ctx = vm.createContext({
    document: {getElementById:element, createElement:() => ({
      set textContent(s) { this.innerHTML = s; },
    })},
    window:{AstrBotPluginPage:{ready:async()=>{},apiGet:async()=>({}),...api}},
    setTimeout(fn) { timers.add(fn); return fn; }, clearTimeout(fn) { timers.delete(fn); },
  });
  vm.runInContext(source, ctx);
  return {ctx, element, timers};
}

test('late response cannot replace another conversation or restart old timer', async () => {
  let resolve;
  const {ctx, element, timers} = page({apiPost: () => new Promise(r => resolve = r)});
  ctx.openChatSession("a", "old");
  const tick = [...timers].at(-1);
  timers.delete(tick);
  const pending = tick();
  const previous = resolve;
  ctx.closeChat();
  ctx.openChatSession("b", "new");
  const count = timers.size;
  previous({messages:[{role:"user",content:"old"}]});
  await pending;
  assert.equal(element('chat-messages').innerHTML, "");
  assert.equal(timers.size, count);
});

test('repeated messages and different ids are retained', () => {
  const {ctx,element} = page();
  ctx.renderMessages(["1","2"].map(message_id => ({role:"user",message_id,content:"same"})));
  assert.equal(element("chat-messages").innerHTML.match(/bubble-user/g).length, 2);
});

test('generated credential shown once, then cleared', async () => {
  const {element} = page({apiPost:async () => ({token:"created-token"})});
  await element("btn-create").click();
  assert.equal(element("created-token").value, "created-token");
  element("btn-created-close").click();
  assert.equal(element("created-token").value, "");
});

test('late session list cannot expose previous account', async () => {
  let resolve;
  const {ctx,element} = page({apiGet:()=>new Promise(r=>resolve=r)});
  ctx.openSessions("a");
  const previous = resolve;
  ctx.openSessions("b");
  previous({sessions:[{id:"private"}]});
  await new Promise(setImmediate);
  assert.doesNotMatch(element("session-list").innerHTML, /private/);
});
