import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const asset = (name) => readFileSync(new URL(`../../src/palimpsest_hub/static/${name}`, import.meta.url), "utf8");
const html = asset("hub.html"), source = asset("hub-base-migrations.js");
const compositions = asset("hub-layer-compositions.js");
const id = (number) => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`;
const digest = (character) => `sha256:${character.repeat(64)}`;
const pins = {
  existing_image_id: id(1), existing_image_manifest_digest: digest("a"),
  old_base_id: id(2), old_base_manifest_digest: digest("b"),
  new_base_id: id(3), new_base_manifest_digest: digest("c"),
};
const reportId = id(4), reportDigest = digest("d"), imageId = id(5), manifestDigest = digest("e");
const oldOs = { family: "ubuntu", version: "22.04" }, newOs = { family: "ubuntu", version: "24.04" };
const hostilePath = "var/lib/dpkg/<img src=x onerror=alert(1)>";
const statement = "Structure check only: it compares paths, kinds, attributes and content identities of the old and new base against the paths the kept layers touch. It does not check ABI, package dependencies, or whether the migrated image runs; that verification is the user's.";
const inherited = [{ role: "existing_image", publication_id: id(1), manifest_digest: digest("a"), report_digest: digest("f"), verdict: "conflict" }];

function sealed({ verdict = "conflict", comparison = "clean", reportID = reportId, reportHash = reportDigest } = {}) {
  const incomplete = comparison === "incomplete";
  return {
    id: reportID, ...pins, report_digest: reportHash, effective_verdict: verdict, requires_risk_acknowledgement: verdict !== "clean",
    report: {
      verdict: comparison, effective_risk_verdict: verdict, inputs_complete: !incomplete,
      requires_risk_acknowledgement: comparison !== "clean", statement,
      existing_os: oldOs, old_base_os: oldOs, new_base_os: newOs, os_release_changed: true,
      findings_truncated: incomplete,
      inherited_risks: verdict === "conflict" && comparison === "clean" ? inherited : [],
      coverage: incomplete ? [{ role: "kept", index: 0, layer: "kept-1", reason: "kept-topology-unavailable" }] : [],
      counts: { conflict: 0, notice: 1, incomplete: Number(incomplete), package_state_conflict: 0 },
      findings: [{ severity: "notice", code: "whiteout-target-changed", path: hostilePath, layer_index: 0, layer: "kept-1", package_state: true }],
    },
  };
}
function image(result = sealed(), extras = {}) {
  const { report } = result;
  return {
    id: imageId, name: "migrated", manifest_digest: manifestDigest,
    manifest: { platform: "linux/amd64", mode: "oci-root" },
    migration: {
      report_id: result.id, report_digest: result.report_digest, verdict: result.effective_verdict,
      comparison_verdict: report.verdict, requires_risk_acknowledgement: result.requires_risk_acknowledgement,
      statement: report.statement, package_state_conflict: report.counts.package_state_conflict,
      coverage: report.coverage, inherited_risks: report.inherited_risks, findings_truncated: report.findings_truncated,
      old_base_os: report.old_base_os, new_base_os: report.new_base_os, os_release_changed: report.os_release_changed,
      original_image_id: pins.existing_image_id, original_image_manifest_digest: pins.existing_image_manifest_digest,
    },
    ...extras,
  };
}
function instance(number, overrides = {}) {
  return { id: id(number), name: `VM ${number}`, status: "retained", image_id: imageId, manifest_digest: manifestDigest,
    resume_eligible: true, migration: image().migration, ...overrides };
}

class Element {
  constructor(tag, text = "", attrs = "") {
    Object.assign(this, { tag, textContent: text, attrs, value: attrs.match(/\bvalue="([^"]*)"/)?.[1] || "",
      checked: /\bchecked\b/.test(attrs), hidden: /\bhidden\b/.test(attrs), disabled: /\bdisabled\b/.test(attrs) });
    this.defaultValue = this.value;
    this.controls = [];
    this.children = [];
    this.listeners = new Map();
  }
  append(...children) { for (const child of children) { child.parent = this; this.children.push(child); } }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  insertBefore(child, target) {
    child.remove();
    this.children.splice(target === null ? this.children.length : this.children.indexOf(target), 0, child);
    child.parent = this;
  }
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; }
  setAttribute(name, value) { this[name] = value; }
  scrollIntoView() {}
  focus() { this.focused = true; }
  reset() { for (const control of this.controls) { control.value = control.defaultValue; control.checked = false; } }
  addEventListener(type, handler) { this.listeners.set(type, handler); }
  dispatch(type, target = this) {
    const handler = this.listeners.get(type);
    assert.ok(handler, `Missing ${type} listener`);
    return handler({ currentTarget: this, target, preventDefault() {} });
  }
  set innerHTML(_) { assert.fail("Server data must not be assigned to innerHTML"); }
  get text() { return [this.textContent, ...this.children.map((child) => child.text)].join(" "); }
}

function dashboard({ checked = sealed(), rows = [], execute, catalog = null } = {}) {
  const elements = new Map([...html.matchAll(/<([a-z][a-z0-9]*)\b([^<>]*\bid="([^"<>]+)"[^<>]*)>/gi)]
    .map(([, tag, attrs, id]) => [id, new Element(tag, "", attrs)]));
  const get = (id) => {
    const element = elements.get(id);
    assert.ok(element, `Unknown dashboard element ${id}`);
    return element;
  };
  for (const [, form, body] of html.matchAll(/<form\b[^>]*\bid="([^"]+)"[^>]*>([\s\S]*?)<\/form>/g)) {
    get(form).controls = [...body.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => get(id));
  }
  const requests = [], originals = [];
  let version = 0, caller = null, issued = 100;
  const Hub = {
    node: (tag, text) => new Element(tag, text), message: (id, text) => { get(id).textContent = text; },
    empty: (host, text) => host.replaceChildren(new Element("p", text)),
    action(text, handler) {
      const button = new Element("button", text);
      button.addEventListener("click", handler);
      return button;
    },
    identity: () => caller, connection: () => version,
    guard: (expected) => () => { if (expected !== version) throw new Error("Connection changed"); },
    report: (expected, id, error) => { if (expected === version) get(id).textContent = error.message; },
    bodyOptions: (method, body) => ({ method, body: JSON.stringify(body) }),
    async json(path, options) {
      const method = options?.method || "GET", body = options ? JSON.parse(options.body) : undefined;
      requests.push({ path, method, body });
      if (execute) {
        const result = execute(path, method, body);
        if (result !== undefined) return result;
      }
      if (path === "/native-instances?limit=50") return rows;
      if (catalog && path === "/published-images?limit=200&offset=0") return { items: catalog };
      if (path === "/base-migrations/check" || path === `/base-migrations/${checked.id}`) return checked;
      if (path === `/base-migrations/${checked.id}/register`) return image(checked);
      if (path === `/published-images/${imageId}`) return image(checked);
      if (path === "/native-instances") return { id: id(6), name: body.name };
      if (/^\/native-instances\/.+\/resume$/.test(path)) return { status: "resuming" };
      assert.fail(`Unexpected ${method} ${path}`);
    },
    inspectPublication: async (id) => { originals.push(id); }, onConnect: [], onDisconnect: [],
  };
  const window = { Hub, crypto: { randomUUID: () => id(++issued) }, addEventListener() {} };
  const context = vm.createContext({ window, document: { getElementById: get } });
  vm.runInContext(source, context, { filename: "hub-base-migrations.js" });
  if (catalog) vm.runInContext(compositions, context, { filename: "hub-layer-compositions.js" });
  function fields(values) { for (const [id, field] of Object.entries(values)) get(id).value = field; }
  function checkFields(overrides = {}) {
    fields(Object.fromEntries(Object.entries({ ...pins, ...overrides }).map(([name, value]) => [`migration-${name.replaceAll("_", "-")}`, value])));
  }
  const fire = (id, event = "submit", target) => get(id).dispatch(event, target);
  return {
    get, fire, fields, Hub, checkFields, requests, originals,
    async connect(upload = true) {
      version++;
      caller = { capabilities: { inventory: true, upload } };
      await Promise.all(Hub.onConnect.map((hook) => hook()));
    },
    disconnect() {
      version++;
      caller = null;
      for (const hook of Hub.onDisconnect) hook();
    },
    submitCheck() { checkFields(); return fire("migration-check-form"); },
    loadReport(id = reportId) { fields({ "migration-report-id": id }); return fire("migration-load-form"); },
    createFields() {
      fields({ "native-create-name": "demo", "native-create-profile": "approved-profile", "native-create-phase": "cpu",
        "native-create-timeout": "30", "native-create-command": "/bin/echo\n\nhello\n" });
    },
    ack(prefix) {
      const control = get(`${prefix}-ack`);
      assert.equal(control.disabled, false);
      assert.equal(control.required, true);
      control.checked = true;
      fire(`${prefix}-form`, "input", control);
    },
    reviewResume(index = 0) { return get("native-instance-list").children[index].children[1].dispatch("click"); },
    mutations: () => requests.filter(({ method, path }) => method === "POST" && path !== "/base-migrations/check"),
  };
}

function button(host, text) {
  const child = host.children.find((element) => element.tag === "button" && element.textContent === text);
  assert.ok(child, `Missing button ${text}`);
  return child;
}

test("check pins all three publications; inherited risk needs a fresh registration acknowledgement", async () => {
  const page = dashboard();
  await page.connect();
  await page.submitCheck();
  assert.deepEqual(page.requests.at(-1), { path: "/base-migrations/check", method: "POST", body: pins });
  assert.match(page.get("migration-report-summary").text, /Comparison verdict clean Effective risk verdict conflict/);
  assert.ok(page.get("migration-report-summary").text.includes(digest("f")), "Inherited report digest is visible");
  assert.ok(page.get("migration-report-summary").text.includes(statement));
  assert.match(page.get("migration-report-summary").text, /Package-state conflicts \(observed\) 0/);
  assert.match(page.get("migration-report-summary").text, /Old base OS ubuntu 22\.04 Replacement base OS ubuntu 24\.04 OS release change Yes/);
  assert.ok(page.get("migration-findings").textContent.includes(hostilePath));
  assert.equal(page.get("migration-register-ack").checked, false);
  page.fields({ "migration-name": "migrated", "migration-visibility": "private" });
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 0);
  page.ack("migration-register");
  page.fields({ "migration-visibility": "internal" });
  page.fire("migration-register-form", "input", page.get("migration-visibility"));
  assert.equal(page.get("migration-register-ack").checked, false);
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 0);
  page.ack("migration-register");
  await page.fire("migration-register-form");
  assert.deepEqual(page.mutations(), [{ path: `/base-migrations/${reportId}/register`, method: "POST", body: {
    request_id: id(101), name: "migrated", visibility: "internal", report_digest: reportDigest, acknowledge_compatibility_risk: true,
  } }]);
  assert.equal(page.get("migration-register-ack").checked, false);
  const receipt = page.get("migration-receipt");
  assert.equal(page.get("migration-register").hidden, true);
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 1);
  assert.ok(receipt.text.includes(`${imageId} · ${manifestDigest}`));
  assert.ok(receipt.text.includes(`${pins.existing_image_id} · ${pins.existing_image_manifest_digest}`));
  await button(receipt, "Read original playbook").dispatch("click");
  assert.deepEqual(page.originals, [pins.existing_image_id]);
});

test("saved clean reports omit acknowledgement and still show structural limits", async () => {
  const page = dashboard({ checked: sealed({ verdict: "clean" }) });
  await page.connect();
  await page.loadReport();
  assert.equal(page.requests.at(-1).path, `/base-migrations/${reportId}`);
  assert.match(page.get("migration-report-summary").text, /clean structure check is not a compatibility guarantee/);
  assert.match(page.get("migration-report-summary").text, /Runtime verification is your responsibility/);
  assert.equal(page.get("migration-register-risk").hidden, true);
  page.get("migration-register-ack").checked = true;
  page.fields({ "migration-name": "clean-replacement", "migration-visibility": "private" });
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 1);
  assert.equal(page.mutations()[0].body.report_digest, reportDigest);
  assert.ok(!("acknowledge_compatibility_risk" in page.mutations()[0].body));
});

test("changed pins discard an in-flight report; a fresh incomplete report shows coverage and clears consent", async () => {
  const incomplete = sealed({ verdict: "incomplete", comparison: "incomplete" });
  let deliver;
  const page = dashboard({ checked: incomplete, execute: (path) => path === "/base-migrations/check" ? new Promise((resolve) => { deliver = resolve; }) : undefined });
  await page.connect();
  const checking = page.submitCheck();
  page.fields({ "migration-new-base-id": id(7) });
  page.fire("migration-check-form", "input");
  deliver(incomplete);
  await checking;
  assert.equal(page.get("migration-report").hidden, true);
  await page.loadReport();
  const text = page.get("migration-report-summary").text;
  assert.match(text, /kept-topology-unavailable/);
  assert.match(text, /Findings truncated Yes/);
  assert.match(text, /Zero observed findings do not rule out/);
  page.ack("migration-register");
  await page.loadReport();
  assert.equal(page.get("migration-register-ack").checked, false);
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 0);
});

test("operator-native creation consumes only the current image's dedicated acknowledgement", async () => {
  const replacement = image(sealed({ reportID: id(11), reportHash: digest("f") }), { id: id(10) });
  const page = dashboard({ execute: (path) => path === `/published-images/${replacement.id}` ? replacement : undefined });
  await page.connect();
  await page.loadReport();
  page.ack("migration-register");
  await page.Hub.selectNativeImage(imageId);
  assert.equal(page.get("migration-register-ack").checked, false);
  assert.equal(page.get("native-create-ack").checked, false);
  page.createFields();
  page.get("native-create-keep").checked = true;
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0, "Retain approval is not acknowledgement");
  page.ack("native-create");
  await page.Hub.selectNativeImage(replacement.id);
  assert.equal(page.get("native-create-ack").checked, false);
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0);
  page.ack("native-create");
  await page.fire("native-create-form");
  assert.deepEqual(page.mutations(), [{ path: "/native-instances", method: "POST", body: {
    request_id: id(101), image_id: replacement.id, name: "demo", profile: "approved-profile", phase: "cpu", timeout: 30,
    command: ["/bin/echo", "", "hello"], keep: true, restart_policy: "no", report_digest: digest("f"), acknowledge_compatibility_risk: true,
  } }]);
  assert.equal(page.get("native-create-ack").checked, false);
});

test("native resume uses the selected retained VM and cannot reuse either a create or another resume acknowledgement", async () => {
  const page = dashboard({ rows: [instance(20), instance(21), instance(22, { resume_eligible: false })] });
  await page.connect();
  assert.equal(page.get("native-instance-list").children[2].children.length, 1);
  await page.Hub.selectNativeImage(imageId);
  page.ack("native-create");
  page.reviewResume();
  assert.equal(page.get("native-create-ack").checked, false);
  await page.fire("native-resume-form");
  assert.equal(page.mutations().length, 0);
  page.ack("native-resume");
  page.reviewResume(1);
  assert.equal(page.get("native-resume-ack").checked, false);
  await page.fire("native-resume-form");
  assert.equal(page.mutations().length, 0);
  page.ack("native-resume");
  await page.fire("native-resume-form");
  assert.deepEqual(page.mutations(), [{ path: `/native-instances/${id(21)}/resume`, method: "POST", body: {
    request_id: id(101), report_digest: reportDigest, acknowledge_compatibility_risk: true,
  } }]);
  assert.equal(page.get("native-resume-form").hidden, true);
  assert.equal(page.get("native-resume-ack").checked, false);
});

test("native hard refusal is displayed; it is never retried or routed to ordinary instances", async () => {
  const page = dashboard({ execute(path) {
    if (path === "/native-instances") throw new Error("403: Native execution requires the exact original caller profile identity");
  } });
  await page.connect();
  await page.Hub.selectNativeImage(imageId);
  page.createFields();
  page.ack("native-create");
  await page.fire("native-create-form");
  assert.match(page.get("native-create-message").textContent, /403.*original caller profile identity/);
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 1);
  page.ack("native-create");
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 2);
  assert.equal(page.mutations()[1].body.request_id, page.mutations()[0].body.request_id);
  assert.ok(page.requests.every(({ path }) => !path.startsWith("/instances")));
});

test("readers can inspect a report and publication, but cannot register, create or resume", async () => {
  const page = dashboard({ rows: [instance(20)] });
  await page.connect(false);
  await page.loadReport();
  await page.Hub.selectNativeImage(imageId);
  assert.equal(page.get("migration-report").hidden, false);
  assert.equal(page.get("native-image-summary").hidden, false);
  assert.equal(page.get("migration-register").hidden, true);
  assert.equal(page.get("native-create-form").hidden, true);
  assert.equal(page.get("native-instance-list").children[0].children.length, 1);
  for (const prefix of ["migration-register", "native-create", "native-resume"]) {
    assert.equal(page.get(`${prefix}-ack`).checked, false);
    page.get(`${prefix}-ack`).checked = true;
    await page.fire(`${prefix}-form`);
  }
  assert.equal(page.mutations().length, 0);
});

test("disconnect clears the full report, targets and consent; a stale registration cannot restore them", async () => {
  let accepted;
  const page = dashboard({ execute: (path) => path.endsWith("/register") ? new Promise((resolve) => { accepted = resolve; }) : undefined });
  await page.connect();
  await page.loadReport();
  page.fields({ "migration-name": "new-image", "migration-visibility": "private" });
  page.ack("migration-register");
  const pending = page.fire("migration-register-form");
  assert.equal(page.get("migration-register-submit").disabled, true);
  page.disconnect();
  assert.equal(page.get("migration-report").hidden, true);
  assert.equal(page.get("migration-report-summary").text.trim(), "");
  assert.equal(page.get("migration-report-id").value, "");
  assert.equal(page.get("migration-register-ack").checked, false);
  accepted(image());
  await pending;
  await page.connect();
  assert.equal(page.get("migration-register-submit").disabled, false);
  assert.equal(page.get("migration-receipt").hidden, true);
  assert.equal(page.get("migration-register-message").textContent, "");
  assert.equal(page.mutations().length, 1);
});

test("a report with different server pins cannot be registered", async () => {
  const page = dashboard({ checked: { ...sealed(), new_base_manifest_digest: digest("f") } });
  await page.connect();
  await page.submitCheck();
  assert.equal(page.get("migration-report").hidden, true);
  assert.equal(page.get("migration-register").hidden, true);
  assert.match(page.get("migration-report-message").textContent, /does not match the requested report and image pins/);
  await page.fire("migration-register-form");
  assert.equal(page.mutations().length, 0);
});

test("published migration metadata does not offer a launch for a different platform", async () => {
  const unsupported = image(sealed(), { manifest: { platform: "linux/arm64", mode: "oci-root" } });
  const page = dashboard({ execute: (path) => path === `/published-images/${imageId}` ? unsupported : undefined });
  await page.connect();
  await page.Hub.selectNativeImage(imageId);
  assert.equal(page.get("native-image-summary").hidden, false);
  assert.equal(page.get("native-create-form").hidden, true);
  assert.match(page.get("native-create-message").textContent, /requires linux\/amd64 OCI-root/);
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0);
});

const published = (number, name, pinDigest, layers) => ({
  id: id(number), name, manifest_digest: digest(pinDigest),
  manifest: { platform: "linux/amd64", mode: "oci-root", layers: layers.map((value) => ({ id: `logical-${value}`, digest: digest(value) })) },
});
const compositionBase = published(31, "Ubuntu", "a", ["1", "2"]);
const firstExtension = published(32, "Python", "b", ["1", "2", "3"]);
const secondExtension = published(33, "Torch", "c", ["1", "2", "4"]);
const unrelated = published(34, "Unrelated", "d", ["1", "5", "6"]);
const candidates = [compositionBase, firstExtension, secondExtension, unrelated];
const basePin = { id: compositionBase.id, digest: compositionBase.manifest_digest };
const firstPin = { id: firstExtension.id, digest: firstExtension.manifest_digest, layer_digest: digest("3") };
const secondPin = { id: secondExtension.id, digest: secondExtension.manifest_digest, layer_digest: digest("4") };
const compositionReportDigest = digest("e"), compositionAckDigest = digest("f");
function compositionResult(layers, verdict = "acknowledgement-required") {
  const risky = verdict === "acknowledgement-required", refused = verdict === "refused";
  return {
    report_digest: compositionReportDigest,
    acknowledgement_digest: risky ? compositionAckDigest : null,
    report: {
      base: { digest: compositionBase.manifest_digest, arch: "linux/amd64", os_family: "ubuntu", os_release: "24.04" },
      verdict, ordered_digests: layers.map((layer) => layer.layer_digest), audience: { visibility: "private" },
      stages: { structure: refused ? "failed" : "passed", filesystem: "passed", distribution_abi: "unverified",
        kernel_device: "unverified", smoke_test: "unverified" },
      refusal_count: Number(refused), acknowledgement_count: Number(risky), package_state_conflict_count: Number(risky),
      all_findings_digest: digest("7"), findings_truncated: false,
      package_state_policy: "Topmost package database wins; lower metadata is not merged.",
      findings: risky ? [{ severity: "acknowledgement", code: "package-state-overlap", path: hostilePath, layer_index: 0 }]
        : refused ? [{ severity: "refusal", code: "identity-restoration", path: "etc/machine-id" }] : [],
    },
  };
}
function compositionSummary(verdict, layers = [firstPin, secondPin]) {
  const { report, ...pins } = compositionResult(layers, verdict);
  return { ...pins, verdict: report.verdict, ordered_digests: report.ordered_digests };
}
function chooseComposition(page, ...layers) {
  page.get("composition-base").value = compositionBase.id;
  page.fire("composition-base", "change");
  for (const layer of layers) {
    const key = `${layer.id}/${layer.layer_digest}`;
    assert.ok(page.get("composition-layer").children.some((option) => option.value === key));
    page.get("composition-layer").value = key;
    page.fire("composition-layer", "change");
    page.fire("composition-add", "click");
  }
}
const publicationPosts = ({ requests }) => requests.filter(({ path }) => path === "/layer-compositions");

test("composition selects source publication pins, checks real DOM order, and requires explicit publish consent", async () => {
  const receipt = { ...published(35, "new-stack", "8", ["1", "2", "4", "3"]), composition: compositionSummary(undefined, [secondPin, firstPin]) };
  const page = dashboard({ catalog: candidates, execute(path, method, body) {
    if (path === "/layer-compositions/check") return compositionResult(body.layers);
    if (path === "/layer-compositions") return receipt;
  } });
  await page.connect();
  chooseComposition(page, firstPin, secondPin);
  const [first, second] = page.get("composition-order").children;
  assert.ok(page.get("composition-layer").children.every(({ textContent }) => !textContent.includes(unrelated.name)));
  button(second.children[1], "Move up").dispatch("click");
  assert.deepEqual(page.get("composition-order").children, [second, first], "Existing DOM rows move into order");
  assert.match(page.get("composition-order-message").textContent, /position 1 of 2/);
  await page.fire("composition-check-form");
  assert.deepEqual(page.requests.at(-1), { path: "/layer-compositions/check", method: "POST", body: { base: basePin, layers: [secondPin, firstPin] } });
  assert.ok(page.get("composition-findings").text.includes(hostilePath));
  assert.match(page.get("composition-summary").text, /private.*unverified.*lower metadata is not merged/);
  page.get("composition-name").value = receipt.name;
  await page.fire("composition-create-form");
  assert.equal(publicationPosts(page).length, 0, "Server digest does not imply consent");
  assert.equal(page.get("composition-create-ack").required, true);
  page.get("composition-create-ack").checked = true;
  await page.fire("composition-create-form");
  assert.deepEqual(publicationPosts(page), [{
    path: "/layer-compositions", method: "POST", body: { request_id: id(101), base: basePin, layers: [secondPin, firstPin],
      name: receipt.name, report_digest: compositionReportDigest, acknowledgement_digest: compositionAckDigest },
  }]);
  assert.equal(page.get("composition-create-ack").checked, false);
  assert.match(page.get("composition-receipt").text, /Published composition.*new-stack/);
  await button(page.get("composition-receipt"), "Read published playbook").dispatch("click");
  assert.deepEqual(page.originals, [receipt.id]);
});

test("refused, mismatched and stale composition reports cannot publish", async () => {
  let resolve, response;
  const page = dashboard({ catalog: candidates, execute(path) {
    if (path === "/layer-compositions/check") return response || new Promise((done) => { resolve = done; });
  } });
  await page.connect();
  chooseComposition(page, firstPin, secondPin);
  const check = page.fire("composition-check-form");
  button(page.get("composition-order").children[1].children[1], "Move up").dispatch("click");
  resolve(compositionResult([firstPin, secondPin]));
  await check;
  assert.equal(page.get("composition-report").hidden, true);
  response = compositionResult([firstPin, secondPin]);
  await page.fire("composition-check-form");
  assert.match(page.get("composition-check-message").text, /does not match/);
  response = compositionResult([secondPin, firstPin], "refused");
  await page.fire("composition-check-form");
  assert.equal(page.get("composition-report").hidden, false);
  assert.match(page.get("composition-findings").text, /identity-restoration.*etc\/machine-id/);
  assert.equal(page.get("composition-create-form").hidden, true);
  assert.equal(page.get("composition-create-ack").disabled, true);
  await page.fire("composition-create-form");
  assert.equal(publicationPosts(page).length, 0);
});

test("composition reorder and disconnect revoke publish consent; readers can check", async () => {
  const page = dashboard({ catalog: candidates, execute(path, method, body) {
    if (path === "/layer-compositions/check") return compositionResult(body.layers);
  } });
  await page.connect();
  chooseComposition(page, firstPin, secondPin);
  await page.fire("composition-check-form");
  page.get("composition-create-ack").checked = true;
  button(page.get("composition-order").children[1].children[1], "Remove").dispatch("click");
  assert.equal(page.get("composition-create-form").hidden, true);
  assert.equal(page.get("composition-create-ack").checked, false);
  await page.fire("composition-check-form");
  page.get("composition-create-ack").checked = true;
  page.disconnect();
  assert.equal(page.get("composition-create-ack").checked, false);
  assert.equal(page.get("composition-report").hidden, true);
  assert.equal(page.get("composition-order").children.length, 0);
  await page.connect(false);
  chooseComposition(page, firstPin);
  await page.fire("composition-check-form");
  assert.equal(page.get("composition-report").hidden, false);
  assert.equal(page.get("composition-create-form").hidden, true);
  await page.fire("composition-create-form");
  assert.equal(publicationPosts(page).length, 0);
});

test("lost composition publication reply reuses request ID only after fresh consent", async () => {
  const receipt = { ...published(35, "retry-stack", "8", ["1", "2", "3"]), composition: compositionSummary(undefined, [firstPin]) };
  let attempts = 0;
  const page = dashboard({ catalog: candidates, execute(path, method, body) {
    if (path === "/layer-compositions/check") return compositionResult(body.layers);
    if (path === "/layer-compositions") {
      if (++attempts === 1) throw new Error("Lost response");
      return receipt;
    }
  } });
  await page.connect();
  chooseComposition(page, firstPin);
  await page.fire("composition-check-form");
  page.get("composition-name").value = receipt.name;
  page.get("composition-create-ack").checked = true;
  await page.fire("composition-create-form");
  assert.match(page.get("composition-create-message").text, /Lost response/);
  await page.fire("composition-create-form");
  assert.equal(attempts, 1);
  page.get("composition-create-ack").checked = true;
  await page.fire("composition-create-form");
  assert.equal(attempts, 2);
  assert.deepEqual(publicationPosts(page)[0].body, publicationPosts(page)[1].body);
});

test("composition native create and resume consume separate action-bound consent", async () => {
  const built = { ...published(35, "new-stack", "8", ["1", "2", "3", "4"]), composition: compositionSummary() };
  const retained = (number, composition) => instance(number, { image_id: built.id, manifest_digest: built.manifest_digest, migration: null, composition });
  const other = { ...compositionSummary(), acknowledgement_digest: digest("9"), report_digest: digest("0") };
  const page = dashboard({ catalog: [], rows: [retained(40, built.composition), retained(41, other)],
    execute: (path) => path === `/published-images/${built.id}` ? built : undefined });
  await page.connect();
  await page.Hub.selectNativeImage(built.id);
  page.createFields();
  assert.equal(page.get("native-create-ack").disabled, true);
  assert.equal(page.get("native-create-composition-ack").required, true);
  page.get("native-create-ack").checked = true;
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0, "Migration approval cannot acknowledge a composition");
  const create = page.get("native-create-composition-ack");
  create.checked = true;
  await page.fire("native-create-form");
  assert.equal(create.checked, false);
  assert.equal(page.mutations()[0].body.composition_acknowledgement_digest, compositionAckDigest);
  assert.ok(!("report_digest" in page.mutations()[0].body));
  assert.ok(!("acknowledge_compatibility_risk" in page.mutations()[0].body));
  page.reviewResume();
  await page.fire("native-resume-form");
  assert.equal(page.mutations().length, 1, "Create consent cannot acknowledge resume");
  const resume = page.get("native-resume-composition-ack");
  resume.checked = true;
  page.reviewResume(1);
  assert.equal(resume.checked, false);
  await page.fire("native-resume-form");
  assert.equal(page.mutations().length, 1, "Consent for one retained VM cannot acknowledge another");
  resume.checked = true;
  await page.fire("native-resume-form");
  assert.deepEqual(page.mutations()[1], {
    path: `/native-instances/${id(41)}/resume`, method: "POST",
    body: { request_id: id(102), composition_acknowledgement_digest: other.acknowledgement_digest },
  });
  assert.equal(resume.checked, false);
  page.reviewResume(1);
  await page.fire("native-resume-form");
  assert.equal(page.mutations().length, 2, "A second resume requires fresh consent");
});

test("clean composition publishes and runs without transmitting an acknowledgement", async () => {
  const built = { ...published(35, "clean-stack", "8", ["1", "2", "3"]), composition: compositionSummary("clean", [firstPin]) };
  const page = dashboard({ catalog: candidates, execute(path, method, body) {
    if (path === "/layer-compositions/check") return compositionResult(body.layers, "clean");
    if (path === "/layer-compositions" || path === `/published-images/${built.id}`) return built;
  } });
  await page.connect();
  chooseComposition(page, firstPin);
  await page.fire("composition-check-form");
  page.get("composition-name").value = built.name;
  assert.equal(page.get("composition-create-risk").hidden, true);
  await page.fire("composition-create-form");
  assert.ok(!("acknowledgement_digest" in publicationPosts(page)[0].body));
  await button(page.get("composition-receipt"), "Review operator-native launch").dispatch("click");
  page.createFields();
  assert.equal(page.get("native-create-composition-ack").disabled, true);
  await page.fire("native-create-form");
  const nativeCreate = page.requests.find(({ path }) => path === "/native-instances");
  assert.ok(nativeCreate && !("composition_acknowledgement_digest" in nativeCreate.body));
});
