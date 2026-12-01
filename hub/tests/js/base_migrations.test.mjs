import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const asset = (name) => readFileSync(new URL(`../../src/palimpsest_hub/static/${name}`, import.meta.url), "utf8");
const html = asset("hub.html"), source = asset("hub-base-migrations.js");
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
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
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

function dashboard({ checked = sealed(), rows = [], execute } = {}) {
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
  vm.runInContext(source, vm.createContext({ window, document: { getElementById: get } }), { filename: "hub-base-migrations.js" });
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
  await page.Hub.selectMigrationImage(imageId);
  assert.equal(page.get("migration-register-ack").checked, false);
  assert.equal(page.get("native-create-ack").checked, false);
  page.createFields();
  page.get("native-create-keep").checked = true;
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0, "Retain approval is not acknowledgement");
  page.ack("native-create");
  await page.Hub.selectMigrationImage(replacement.id);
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
  await page.Hub.selectMigrationImage(imageId);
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
  await page.Hub.selectMigrationImage(imageId);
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
  await page.Hub.selectMigrationImage(imageId);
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
  await page.Hub.selectMigrationImage(imageId);
  assert.equal(page.get("native-image-summary").hidden, false);
  assert.equal(page.get("native-create-form").hidden, true);
  assert.match(page.get("native-create-message").textContent, /requires linux\/amd64 OCI-root/);
  await page.fire("native-create-form");
  assert.equal(page.mutations().length, 0);
});
