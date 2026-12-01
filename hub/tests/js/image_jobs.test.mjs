import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const asset = (name) => readFileSync(new URL(`../../src/palimpsest_hub/static/${name}`, import.meta.url), "utf8");
class Element {
  constructor(text = "") { this.textContent = text; this.value = ""; this.children = []; this.elements = []; this.listeners = new Map(); this.disabled = false; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(type, fn) { this.listeners.set(type, fn); }
  async dispatch(type) { await this.listeners.get(type)({ preventDefault() {}, currentTarget: this }); }
  reportValidity() { return true; }
  reset() { for (const field of this.elements) { field.value = ""; field.checked = false; } }
}

function dashboard({ admit = async () => ({ id: "job-1", status: "queued" }), upload = true, jobDetail = null } = {}) {
  const elements = new Map([...asset("hub.html").matchAll(/\bid="([^"]+)"/g)].map((match) => [match[1], new Element()]));
  const get = (id) => { assert.ok(elements.has(id), `Missing markup: ${id}`); return elements.get(id); };
  let now = 0, issued = 0, timerId = 0;
  const requests = [], timers = new Map(), selected = [], jobs = [];
  const window = {
    crypto: { randomUUID: () => `request-${++issued}` }, addEventListener() {},
    setTimeout: (fn) => { timers.set(++timerId, fn); return timerId; }, clearTimeout: (id) => timers.delete(id),
  };
  const context = vm.createContext({
    window, document: { getElementById: get, createElement: () => new Element() }, Headers, AbortController,
    URLSearchParams, Date: { now: () => now },
    fetch: async (path, options) => {
      const method = options.method || "GET";
      requests.push({ path, ...options });
      assert.equal(options.headers.get("X-Auth-Token"), "synthetic-not-a-real-token");
      assert.equal(options.headers.get("X-Project-Id"), "project-1");
      if (path === "/v1/me") return Response.json({ user_id: "user-1", project_id: "project-1", roles: ["member"], capabilities: { upload, inventory: true } });
      if (path === "/v1/image-jobs?limit=100") return Response.json(jobs);
      if (path === "/v1/image-jobs/job-1" && jobDetail) return Response.json(jobDetail);
      if (path === "/v1/git-credentials" && method === "DELETE") return new Response(null, { status: 204 });
      if (method === "POST") {
        const answer = await admit(path, options);
        return answer instanceof Response ? answer : Response.json(answer, { status: 202 });
      }
      assert.ok(path.startsWith("/v1/layers?") || path.startsWith("/v1/builds?"), path);
      return Response.json([]);
    },
  });
  vm.runInContext(asset("hub.js"), context);
  window.Hub.selectPlaybook = async (id) => selected.push(id);
  vm.runInContext(asset("hub-image-jobs.js"), context);
  get("git-link-form").elements = [get("git-link-repository")];
  for (const [id, value] of Object.entries({
    "image-job-kind": "git", "image-job-name": "demo", "image-job-visibility": "internal",
    "image-job-os-family": "ubuntu", "image-job-os-version": "24.04",
    "image-job-repo": "https://github.com/example/project.git", "image-job-revision": "a".repeat(40),
    "image-job-context": "subdir", "image-job-path": "docker/Dockerfile",
  })) get(id).value = value;
  return {
    get, requests, timers, jobs, selected, window,
    advance: (milliseconds) => { now += milliseconds; },
    async connect() {
      get("token").value = "synthetic-not-a-real-token"; get("project").value = "project-1";
      await get("auth-form").dispatch("submit");
      assert.match(get("connection").textContent, /Connected/);
    },
    disconnect: () => get("disconnect").dispatch("click"),
    submit: () => get("image-job-form").dispatch("submit"),
    posts: () => requests.filter((request) => request.method === "POST"),
  };
}

test("legacy Git submission sends pinned context, path, name and audience without a credential", async () => {
  const page = dashboard(); await page.connect();
  await page.submit();
  const request = page.posts()[0];
  assert.equal(request.path, "/v1/git-builds");
  assert.deepEqual(JSON.parse(request.body), {
    name: "demo", visibility: "internal", os_family: "ubuntu", os_version: "24.04", request_id: "request-1",
    repo_url: "https://github.com/example/project.git", revision: "a".repeat(40),
    dockerfile_path: "docker/Dockerfile", context_subdir: "subdir",
  });
  assert.match(page.get("image-job-message").textContent, /job-1.*queued/);
  assert.equal(page.posts().length, 1);
  await page.disconnect();
});

for (const [kind, path] of [["registry", "/v1/registry-imports"], ["dockerfile", "/v1/dockerfile-builds"]]) {
  test(`${kind} submission uses its own descriptor and hides inactive required fields`, async () => {
    const page = dashboard(); await page.connect();
    page.get("image-job-kind").value = kind; await page.get("image-job-kind").dispatch("change");
    assert.equal(page.get("image-job-git-fields").disabled, true);
    assert.equal(page.get(`image-job-${kind}-fields`).hidden, false);
    page.get("image-job-reference").value = "docker.io/library/ubuntu:24.04";
    page.get("image-job-dockerfile").value = "FROM ubuntu:24.04\nCMD [\"/bin/true\"]";
    page.get("image-job-context-digest").value = `sha256:${"b".repeat(64)}`;
    await page.submit();
    const request = page.posts()[0], body = JSON.parse(request.body);
    assert.equal(request.path, path);
    assert.equal(body.repo_url, undefined);
    if (kind === "registry") assert.equal(body.reference, "docker.io/library/ubuntu:24.04");
    else { assert.match(body.dockerfile, /^FROM ubuntu/); assert.equal(body.context_digest, `sha256:${"b".repeat(64)}`); }
    await page.disconnect();
  });
}

test("job status reads complete output, shows errors, and selects a playbook without resubmission", async () => {
  const page = dashboard(); await page.connect();
  page.jobs.push({ id: "job-1", request_id: "request-1", name: "demo", kind: "git", visibility: "internal", status: "building" });
  await page.get("refresh-image-jobs").dispatch("click");
  assert.equal(page.timers.size, 1);
  page.jobs[0].status = "complete"; page.jobs[0].published_image_id = "image-1";
  page.jobs[0].output_digests = [`sha256:${"c".repeat(64)}`];
  const poll = [...page.timers.values()][0]; page.timers.clear(); await poll();
  const select = page.get("image-job-list").children[0].children[1].children[0];
  assert.equal(select.textContent, "Select output"); await select.dispatch("click");
  assert.deepEqual(page.selected, ["image-1"]);
  assert.equal(page.timers.size, 0); assert.equal(page.posts().length, 0);
  page.jobs[0].status = "error"; page.jobs[0].error_code = "build_failed";
  await page.get("refresh-image-jobs").dispatch("click");
  assert.match(page.get("image-job-list").children[0].children[0].children[2].textContent, /build_failed/);
  await page.disconnect();
});

for (const [status, retryAfter, guidance] of [[409, "10", /Request not applied/], [503, "1", /Outcome unknown/]]) {
  test(`${status} exposes Retry-After and never auto-repeats admission`, async () => {
    const page = dashboard({ admit: async () => Response.json({ detail: "busy" }, { status, headers: { "Retry-After": retryAfter } }) });
    await page.connect(); await page.submit();
    assert.match(page.get("image-job-message").textContent, guidance);
    assert.match(page.get("image-job-message").textContent, new RegExp(`Retry-After: ${retryAfter}`));
    assert.equal(page.get("image-job-submit").disabled, true);
    await page.get("refresh-image-jobs").dispatch("click"); await page.submit();
    assert.equal(page.posts().length, 1);
    page.advance(Number(retryAfter) * 1000);
    const release = [...page.timers.values()][0]; page.timers.clear(); release();
    assert.equal(page.get("image-job-submit").disabled, false);
    assert.equal(page.posts().length, 1);
    // Only a new, explicit submit can replay; unchanged descriptor keeps the original UUID.
    await page.submit();
    assert.equal(JSON.parse(page.posts()[0].body).request_id, JSON.parse(page.posts()[1].body).request_id);
    await page.disconnect();
    assert.equal(page.timers.size, 0, "Disconnect cancels the new cooldown timer");
  });
}

test("reader cannot submit and disconnect cancels polling without repeating a job", async () => {
  const reader = dashboard({ upload: false }); await reader.connect(); await reader.submit();
  assert.equal(reader.get("image-job-submit").disabled, true); assert.equal(reader.posts().length, 0);
  await reader.disconnect();
  let finish;
  const page = dashboard({ admit: () => new Promise((resolve) => { finish = resolve; }) });
  await page.connect(); const pending = page.submit();
  assert.equal(page.get("image-job-submit").disabled, true);
  await page.submit(); assert.equal(page.posts().length, 1);
  await page.disconnect(); await page.connect();
  finish({ id: "stale-job", status: "queued" }); await pending;
  assert.equal(page.get("image-job-message").textContent, "");
  assert.equal(page.get("image-job-submit").disabled, false);
  assert.equal(page.posts().length, 1); assert.equal(page.timers.size, 0);
  await page.disconnect();
});

test("confirmed admission allows an explicit new job with the same descriptor after failure", async () => {
  let admitted = 0;
  const page = dashboard({ admit: async () => ({ id: `job-${++admitted}`, status: "queued" }) });
  await page.connect(); await page.submit();
  page.jobs.push({ id: "job-1", status: "error", name: "demo", kind: "git", visibility: "internal", error_code: "worker_interrupted" });
  await page.get("refresh-image-jobs").dispatch("click");
  await page.submit();
  assert.equal(page.posts().length, 2);
  assert.notEqual(JSON.parse(page.posts()[0].body).request_id, JSON.parse(page.posts()[1].body).request_id);
  assert.match(page.get("image-job-message").textContent, /job-2/);
  await page.disconnect();
});

test("new image fields enforce valid Unicode-sets patterns used by browser constraints", () => {
  const html = asset("hub.html");
  for (const id of ["image-job-name"]) {
    const pattern = html.match(new RegExp(`<input id="${id}"[^>]*pattern="([^"]+)"`))[1];
    const constraint = new RegExp(`^(?:${pattern})$`, "v");
    assert.equal(constraint.test("valid-name.1"), true);
    assert.equal(constraint.test("invalid/name"), false);
  }
});

test("linked Git authorizes, registers, builds an explicit SHA and reads private provenance only on demand", async () => {
  const repo = "https://github.com/example/project", revision = "a".repeat(40);
  const page = dashboard({
    jobDetail: { id: "job-1", published_image_id: "image-1", git: { repo_url: repo, revision, dockerfile_path: "Dockerfile", context_digest: "sha256:digest" } },
    admit: async (path) => {
      if (path === "/v1/git-credentials/device") return { request_id: "challenge", user_code: "ABCD-EFGH", expires_in: 900 };
      if (path === "/v1/git-credentials/device/challenge/poll") return { status: "connected", expires_at: "2026-12-01T10:00:00Z" };
      if (path === "/v1/git-repositories") return { id: "link", repo_url: repo, clone_url: `${repo}.git` };
      assert.equal(path, "/v1/git-builds");
      return { id: "job-1", status: "queued" };
    },
  });
  await page.connect();
  assert.equal(page.get("git-link-poll").disabled, true);
  await page.get("git-link-start").dispatch("click");
  assert.match(page.get("git-link-message").textContent, /ABCD-EFGH/);
  await page.get("git-link-poll").dispatch("click");
  assert.match(page.get("git-link-message").textContent, /GitHub connected/);
  assert.equal(page.get("git-link-poll").disabled, true);
  page.get("git-link-repository").value = repo;
  await page.get("git-link-form").dispatch("submit");
  assert.deepEqual(JSON.parse(page.posts()[2].body), { repo_url: repo });
  assert.match(page.get("git-link-message").textContent, /Clone directly/);
  assert.equal(page.get("image-job-repo").value, repo);
  assert.equal(page.get("image-job-revision").value, "");
  assert.equal(page.get("image-job-registered").checked, true);
  assert.equal(page.posts().length, 3, "Linking never submits a build");
  page.get("image-job-revision").value = revision;
  await page.submit();
  assert.equal(JSON.parse(page.posts()[3].body).registered, true);
  assert.equal(JSON.parse(page.posts()[3].body).revision, revision);
  page.jobs.push({ id: "job-1", name: "demo", kind: "dockerfile", status: "complete", registered_git: true });
  await page.get("refresh-image-jobs").dispatch("click");
  assert.ok(!page.requests.some(({ path }) => path === "/v1/image-jobs/job-1"));
  const details = page.get("image-job-list").children[0].children[1].children[0];
  assert.equal(details.textContent, "Show Git provenance");
  await details.dispatch("click");
  assert.match(page.get("image-job-message").textContent, new RegExp(revision));
  assert.match(page.get("image-job-message").textContent, /image-1/);
  await page.get("git-link-disconnect").dispatch("click");
  assert.match(page.get("git-link-message").textContent, /forgot your GitHub credential/);
  await page.disconnect();
  assert.equal(page.get("image-job-repo").value, "");
  assert.equal(page.get("image-job-revision").value, "");
});

test("resolving a link confirms access without claiming a new registration", async () => {
  const repo = "https://github.com/example/project";
  const page = dashboard({ admit: async (path) => {
    assert.equal(path, "/v1/git-repositories/resolve");
    return { id: "link", repo_url: repo, clone_url: `${repo}.git` };
  } });
  await page.connect();
  page.get("git-link-repository").value = repo;
  await page.get("git-link-resolve").dispatch("click");
  assert.match(page.get("git-link-message").textContent, /Link access confirmed/);
  assert.doesNotMatch(page.get("git-link-message").textContent, /Repository linked/);
  assert.equal(page.get("image-job-repo").value, repo);
  assert.equal(page.posts().length, 1);
  await page.disconnect();
});

test("an expired GitHub device challenge disables further polls", async () => {
  const page = dashboard({ admit: async (path) => {
    if (path === "/v1/git-credentials/device") return { request_id: "expired", user_code: "ABCD-EFGH" };
    assert.equal(path, "/v1/git-credentials/device/expired/poll");
    return Response.json({ detail: "GitHub authorization is no longer available" }, { status: 404 });
  } });
  await page.connect();
  await page.get("git-link-start").dispatch("click");
  assert.equal(page.get("git-link-poll").disabled, false);
  await page.get("git-link-poll").dispatch("click");
  assert.equal(page.get("git-link-poll").disabled, true);
  assert.match(page.get("git-link-message").textContent, /authorization is no longer available/);
  await page.disconnect();
});

test("dashboard never offers a raw provider credential field", () => {
  const html = asset("hub.html");
  assert.doesNotMatch(html, /name="credential_ref"/);
  assert.match(html, /<input id="image-job-registered" name="registered" type="checkbox"/);
  assert.match(html, /no credentials belong in URLs or Dockerfiles/i);
});
