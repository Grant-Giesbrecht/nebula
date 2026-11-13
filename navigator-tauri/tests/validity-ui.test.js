// jsdom harness for validity status in the Navigator.
//
//     cd navigator-tauri && npm install && npm test
//
// A flagged file must be impossible to mistake for a good one: a chip ahead
// of its tags, a coloured filename, nothing at all for normal. Changing the
// status goes through a dialog that will not submit without a reason, and
// a multi-selection changes every picked file in one call.

const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { JSDOM } = require("jsdom");

process.on("unhandledRejection", (e) => {
  console.log("unhandled rejection:", e && (e.stack || e.message || String(e)));
});

const SRC = path.resolve(__dirname, "..", "src");

let failures = 0, checks = 0;
function ok(cond, what) {
  checks++;
  if (cond) { console.log(`  ok  ${what}`); }
  else { failures++; console.log(`  FAIL ${what}`); }
}
function eq(got, want, what) { ok(got === want, `${what} (got ${JSON.stringify(got)})`); }

async function main() {
  const html = fs.readFileSync(path.join(SRC, "index.html"), "utf8");
  const dom = new JSDOM(html, { runScripts: "outside-only", pretendToBeVisual: true,
                               url: "http://localhost/" });
  const win = dom.window;

  const calls = [];
  let reply = () => ({});
  win.__TAURI__ = {
    core: { invoke: async (cmd, payload) => { calls.push(payload); return reply(payload); } },
    event: { listen: async () => () => {} },
    window: { getCurrentWindow: () => ({ label: "main", listen: async () => {} }) },
    webviewWindow: { WebviewWindow: function () {} },
    dialog: {}, opener: {}, path: {},
  };
  Object.defineProperty(win.navigator, "clipboard", {
    value: { writeText: async () => {} }, configurable: true,
  });
  win.matchMedia = win.matchMedia || (() => ({ matches: false, addListener() {}, addEventListener() {} }));

  const ctx = dom.getInternalVMContext();
  const run = (code) => new vm.Script(code).runInContext(ctx);
  try {
    run(fs.readFileSync(path.join(SRC, "main.js"), "utf8"));
  } catch (e) {
    console.log("main.js threw while loading:", e.message);
    process.exit(1);
  }
  await new Promise((r) => setTimeout(r, 30));

  const $ = (id) => win.document.getElementById(id);
  const tick = () => new Promise((r) => setTimeout(r, 10));
  const toasts = [];
  win.__toasts = toasts;
  const menus = [];
  win.__menus = menus;
  run("toast = (m) => { window.__toasts.push(m); };");
  run("showMenu = (x, y, entries) => { window.__menus.push(entries); };");
  run(`archive = "lab";
       curSession = { run_id: "S-26-0001", path: "/a/S-26-0001" };
       viewCfg.itemTags = true;
       const mk = (name, lvl, tags) => ({ name, display_name: name, status: "paired",
         status_label: "paired", has_artifact: true, has_sidecar: true, detail: name,
         user_tags: tags || [], user_comment: "", validity: lvl,
         validity_reason: lvl ? "bad cable" : "", validity_by: lvl ? "g" : "",
         validity_at: lvl ? "2026-11-10T10:00:00-07:00" : "" });
       items = [mk("good.csv", 0, ["t1"]), mk("warn.csv", 1, ["t1"]),
                mk("err.csv", 2, []), mk("crit.csv", 3, [])];
       shownItems = items.slice();`);

  console.log("the list marks flagged files and leaves normal ones alone");
  const host = win.document.createElement("div");
  host.innerHTML = win.listHTML();
  const rowFor = (n) => [...host.querySelectorAll("tr")].find((tr) => tr.textContent.includes(n));
  eq(rowFor("good.csv").querySelector(".vchip"), null, "normal has no chip");
  eq(rowFor("good.csv").querySelector(".fname").className, "fname", "and a plain filename");
  const warnRow = rowFor("warn.csv");
  ok(warnRow.querySelector(".vchip.v1"), "warning has a warning chip");
  ok(warnRow.querySelector(".fname").classList.contains("v1"), "and an amber filename");
  const chips = [...warnRow.querySelectorAll(".rowchips > *")];
  ok(chips[0].classList.contains("vchip") && chips[1].dataset.tag === "t1",
     "the status chip comes before the tags");
  ok(rowFor("err.csv").querySelector(".fname").classList.contains("v2"), "error filename is red");
  ok(rowFor("crit.csv").querySelector(".vchip.v3"), "critical has its own chip");
  ok(warnRow.querySelector(".vchip").title.includes("bad cable"), "the chip's tooltip carries the reason");

  console.log("the context menu offers a batch change for a multi-selection");
  run(`picked = [items[0], items[2]]; selected = items[2];`);
  win.showItemMenu(0, 0);
  const labels = menus[0].filter((e) => e.label).map((e) => e.label);
  ok(labels.includes("Set validity status (2 files)…"), "the entry names the count");

  console.log("the dialog will not submit without a status and a reason");
  reply = () => ({});
  win.openValidityDialog(run("picked"));
  ok($("validityScrim").classList.contains("show"), "the dialog opened");
  eq($("validityLevels").querySelectorAll("[data-level]").length, 4, "four fixed levels");
  ok($("validityLevels").querySelector('[data-level="3"]').title, "each level explains itself on hover");
  ok($("validityOk").disabled, "Save is disabled with nothing chosen");
  $("validityLevels").querySelector('[data-level="3"]').onclick();
  ok($("validityOk").disabled, "still disabled with no reason");
  $("validityReason").value = "house caught fire";
  $("validityReason").oninput();
  ok(!$("validityOk").disabled, "enabled once both are given");
  eq($("validityOk").textContent, "Save edits (2 files)", "and says how many files");

  console.log("recording sends every picked file in one call and updates the list");
  calls.length = 0;
  reply = (p) => p.op !== "set_validity" ? {} : ({ results: p.args.targets.map((t) => ({
    ...t, ok: true, level: 3, status: "critical", reason: p.args.reason, by: "g",
    at: "2026-11-10T11:00:00-07:00" })) });
  await win.applyValidity();
  await tick();
  const sv = calls.find((c) => c.op === "set_validity");
  ok(sv, "set_validity was called");
  eq(sv && sv.args.targets.length, 2, "with both files");
  eq(sv && sv.args.level, 3, "at the chosen level");
  eq(sv && sv.args.reason, "house caught fire", "with the reason");
  eq(run("items[0].validity"), 3, "the in-memory item is updated");
  ok($("validityScrim").classList.contains("show"), "the dialog stays open after saving");
  eq($("validityReason").value, "", "the reason is cleared for the next update");
  ok($("validityOk").disabled, "and Save edits is disabled again");
  eq($("validityFileList").querySelectorAll(".vchip.v3").length, 2, "the file list shows the new status");

  console.log("on a single file, saving refreshes the history in place");
  win.openValidityDialog([run("items[1]")]);
  await tick();
  calls.length = 0;
  reply = (p) => p.op === "set_validity"
    ? { results: p.args.targets.map((t) => ({ ...t, ok: true, level: 2, status: "error",
        reason: p.args.reason, by: "g", at: "2026-11-10T12:00:00-07:00" })) }
    : p.op === "validity_history"
      ? { history: [{ level: 2, status: "error", reason: "second look", by: "g",
                      at: "2026-11-10T12:00:00-07:00" }] }
      : {};
  $("validityLevels").querySelector('[data-level="2"]').onclick();
  $("validityReason").value = "second look"; $("validityReason").oninput();
  await win.applyValidity();
  await tick();
  ok(calls.some((c) => c.op === "validity_history"), "the history is re-read");
  ok($("validityHistory").textContent.includes("second look"), "and shows the new entry");

  console.log(`\n${checks - failures}/${checks} assertions passed`);
  process.exit(failures ? 1 : 0);
}

main().catch((e) => { console.log(e && e.stack || e); process.exit(1); });
