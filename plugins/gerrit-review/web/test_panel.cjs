"use strict";
const assert = require("node:assert/strict");
const {parseDiff, reviewPrompt} = require("./panel.js");
const diff = ["diff --git a/a b/a", "--- a/a", "+++ b/a", "@@ -2,2 +2,3 @@ fn", " same", "-old", "+new", "+extra", "\\ No newline at end of file"].join("\n");
const rows = parseDiff(diff);
assert.equal(rows[2].kind, "meta", "+++ header is not an added source line");
assert.deepEqual(rows[4], {kind:"context", oldLine:2, newLine:2, sign:" ", text:"same"});
assert.equal(rows[5].oldLine, 3);
assert.equal(rows[6].newLine, 3);
assert.equal(rows[7].newLine, 4);
assert.equal(rows[8].kind, "meta");
assert.equal(parseDiff("@@ -0,0 +1,2 @@\n+<script>\n+")[2].newLine, 2);
assert.equal(parseDiff("@@ -9,1 +8,0 @@\n-gone")[1].oldLine, 9);
// Pagination is joined with a newline, preserving the preceding hunk's counters.
const lines = diff.split("\n");
const paged = parseDiff(lines.slice(0, 6).join("\n") + "\n" + lines.slice(6).join("\n"));
assert.equal(paged[6].newLine, 3, "A page beginning mid-hunk keeps the source line counter");
assert.equal(paged[7].newLine, 4);
const prompt = reviewPrompt({url:"https://review.example.com/c/x/+/123/2", revision:"a".repeat(40), patchset:2, baseRevision:"b".repeat(40), change:123}, "test");
assert.ok(prompt.includes("a".repeat(40)));
assert.ok(prompt.includes("gerrit_save_findings"));
assert.ok(prompt.includes("不要向 Gerrit 发布评论"));
console.log("Panel diff/source locations and pinned review prompt passed.");

const {renderModels} = require("./panel.js");
global.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
const selector = {dataset:{}, replaceChildren(...options) { this.options = options; }};
const session = {sessionId:"session", threadId:"thread", model:"a", models:{a:"A", b:"B"}};
renderModels(selector, session);
assert.equal(selector.value, "a");
selector.value = "b";
renderModels(selector, {...session, cursor:2});
assert.equal(selector.value, "b", "Polling must preserve a pending selection");
renderModels(selector, {...session, threadId:"other"});
assert.equal(selector.value, "a");
renderModels(selector, {model:"legacy"});
assert.equal(selector.value, "");
assert.equal(selector.options[0].text, "legacy");

// A click during the one-second poll must trigger a second RPC.
async function reconnectDuringPoll() {
  const source = require("node:fs").readFileSync(require.resolve("./panel.js"), "utf8");
  const refresh = source.slice(source.indexOf("async function refreshSession"), source.indexOf("async function sendMessage"));
  const button = {}, requests = [], notices = [];
  let finishPoll;
  const poll = new Promise(resolve => { finishPoll = resolve; });
  const context = {
    state: {sessionGeneration:0}, $: id => id === "server" ? {value:"test"} : button,
    renderSession() {}, notice: text => notices.push(text),
    call: async (_, args) => {
      requests.push(args.reconnect);
      if (!args.reconnect) await poll;
      return {models:{one:"One",two:"Two"}};
    }
  };
  require("node:vm").runInNewContext(refresh, context);
  const pending = context.refreshSession();
  await context.refreshSession(true);
  assert.equal(button.disabled, true);
  finishPoll();
  await pending;
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests, [false, true]);
  assert.equal(button.disabled, false);
  assert.match(notices[0], /2 个模型/);
}
reconnectDuringPoll().catch(error => { console.error(error); process.exitCode = 1; });
