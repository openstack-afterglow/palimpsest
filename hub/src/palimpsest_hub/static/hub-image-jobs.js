"use strict";

// Image admission only. The isolated worker builds and publishes; this page polls job receipts.
(() => {
  const { node, action, empty, message, api, json, bodyOptions, guard, report, connection, identity } = window.Hub;
  const $ = (id) => document.getElementById(id);
  let pending = null, sending = false, timer = null, retryTimer = null, requestVersion = 0, quietRounds = 0, lastSeen = "", retryAt = 0;
  let githubChallenge = null, githubBusy = false;

  function controls() {
    const kind = $("image-job-kind").value;
    $("image-job-form").action = `/v1/${{ git: "git-builds", registry: "registry-imports", dockerfile: "dockerfile-builds" }[kind]}`;
    for (const name of ["git", "registry", "dockerfile"]) {
      const group = $(`image-job-${name}-fields`);
      group.hidden = name !== kind;
      group.disabled = name !== kind || sending || !identity()?.capabilities.upload;
    }
    $("image-job-submit").disabled = sending || !identity()?.capabilities.upload || Date.now() < retryAt;
    const githubDisabled = githubBusy || !identity()?.capabilities.upload;
    for (const id of ["git-link-start", "git-link-disconnect", "git-link-submit", "git-link-resolve"]) {
      $(id).disabled = githubDisabled;
    }
    $("git-link-poll").disabled = githubDisabled || !githubChallenge;
  }

  async function listJobs(automatic = false) {
    const version = connection(), request = ++requestVersion, check = guard(version), container = $("image-job-list");
    if (!automatic) quietRounds = 0;
    try {
      if (!identity()?.capabilities.inventory) return empty(container, "This identity has no read authority for image jobs.");
      const jobs = await json("/image-jobs?limit=100"); check();
      if (request !== requestVersion) return;
      container.replaceChildren();
      if (!jobs.length) empty(container, "No image jobs submitted by you in this project.");
      for (const job of jobs) {
        const row = node("div", "", "row"), left = node("div", "", "row-main"), buttons = node("div", "", "row-actions");
        left.append(node("strong", job.name), node("span", job.status, `status ${job.status}`));
        left.append(node("div", `${job.kind} · ${job.visibility}${job.error_code ? ` · ${job.error_code}` : ""}`, "meta"));
        left.append(node("code", job.id), node("div", `Request: ${job.request_id}`, "meta"));
        if (job.registered_git) {
          buttons.append(action("Show Git provenance", async () => {
            try {
              const receipt = await json(`/image-jobs/${job.id}`); check();
              const git = receipt.git;
              message("image-job-message", git
                ? `Job ${receipt.id}: ${git.repo_url} at ${git.revision} · ${git.dockerfile_path} · context ${git.context_digest} · image ${receipt.published_image_id || "not published"}`
                : "Git provenance is not available to this identity. Check current Hub and GitHub access.");
            } catch (error) { report(version, "image-job-message", error); }
          }));
        }
        if (job.status === "complete" && job.output_digests?.length) {
          left.append(node("div", `${job.output_digests.length} output layers${job.published_image_id ? ` · Published image: ${job.published_image_id}` : ""}`, "meta"));
          buttons.append(action("Select output", async () => {
            try { await window.Hub.selectPlaybook(job.published_image_id || job.id); check(); }
            catch (error) { report(version, "image-job-message", error); }
          }));
        }
        row.append(left, buttons); container.append(row);
      }
      window.clearTimeout(timer);
      const seen = JSON.stringify(jobs.map((job) => [job.id, job.status, job.error_code, job.published_image_id]));
      quietRounds = seen === lastSeen ? quietRounds + 1 : 0;
      lastSeen = seen;
      controls();
      if (jobs.some((job) => ["queued", "building"].includes(job.status))) {
        if (quietRounds < 60) timer = window.setTimeout(() => listJobs(true), 10000);
        else message("image-job-message", "No job changed for ten minutes; automatic reads stopped. Use Refresh jobs.");
      }
    } catch (error) { if (version === connection() && request === requestVersion) empty(container, error.message); }
  }

  $("image-job-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (sending || !identity()?.capabilities.upload || Date.now() < retryAt) return;
    const version = connection(), check = guard(version), kind = $("image-job-kind").value;
    const body = {
      name: $("image-job-name").value.trim(), visibility: $("image-job-visibility").value,
      os_family: $("image-job-os-family").value.trim(), os_version: $("image-job-os-version").value.trim(),
    };
    let path;
    if (kind === "git") {
      path = "/git-builds";
      Object.assign(body, {
        repo_url: $("image-job-repo").value.trim(), revision: $("image-job-revision").value.trim(),
        dockerfile_path: $("image-job-path").value.trim(), context_subdir: $("image-job-context").value.trim(),
      });
      if ($("image-job-registered").checked) body.registered = true;
    } else if (kind === "registry") {
      path = "/registry-imports";
      body.reference = $("image-job-reference").value.trim();
    } else {
      path = "/dockerfile-builds";
      body.dockerfile = $("image-job-dockerfile").value;
      const digest = $("image-job-context-digest").value.trim();
      if (digest) body.context_digest = digest;
    }
    const fingerprint = JSON.stringify([path, body]);
    // Only an unconfirmed admission keeps its UUID for an explicit unchanged-descriptor replay.
    if (!pending || pending.fingerprint !== fingerprint) pending = { fingerprint, id: window.crypto.randomUUID() };
    const requestId = pending.id;
    sending = true; controls();
    try {
      const job = await json(path, bodyOptions("POST", { ...body, request_id: requestId })); check();
      pending = null;
      message("image-job-message", `Job ${job.id} accepted (${job.status}). The worker publishes its output; select it below when complete. No automatic submission repeat is sent.`);
      await listJobs();
    } catch (error) {
      if (version === connection()) {
        const seconds = Number(error.retryAfter);
        if (Number.isFinite(seconds) && seconds > 0) {
          retryAt = Date.now() + seconds * 1000;
          window.clearTimeout(retryTimer);
          retryTimer = window.setTimeout(() => { if (version === connection()) controls(); }, seconds * 1000);
        }
        message("image-job-message", `${error.message} Request ID: ${requestId}. Refresh jobs to reconcile admission before any explicit resubmission; keep this descriptor unchanged.`);
      }
    } finally { if (version === connection()) { sending = false; controls(); } }
  });
  async function githubTask(task) {
    if (githubBusy || !identity()?.capabilities.upload) return;
    const version = connection(), check = guard(version);
    githubBusy = true; controls();
    try { await task(check); }
    catch (error) { report(version, "git-link-message", error); }
    finally { if (version === connection()) { githubBusy = false; controls(); } }
  }

  $("git-link-start").addEventListener("click", () => githubTask(async (check) => {
    const result = await json("/git-credentials/device", bodyOptions("POST", {})); check();
    githubChallenge = result.request_id;
    message("git-link-message", `Enter ${result.user_code} at GitHub device verification, then check authorization. Code expires in ${result.expires_in} seconds.`);
  }));
  $("git-link-poll").addEventListener("click", () => githubTask(async (check) => {
    let result;
    try {
      result = await json(`/git-credentials/device/${githubChallenge}/poll`, bodyOptions("POST", {})); check();
    } catch (error) {
      if (error.status === 404) {
        check();
        githubChallenge = null;
      }
      throw error;
    }
    if (result.status === "connected") {
      githubChallenge = null;
      message("git-link-message", `GitHub connected until ${result.expires_at}.`);
    } else {
      message("git-link-message", `GitHub approval is pending. Wait ${result.interval} seconds, then check again.`);
    }
  }));
  $("git-link-disconnect").addEventListener("click", () => githubTask(async (check) => {
    await api("/git-credentials", { method: "DELETE" }); check();
    githubChallenge = null;
    message("git-link-message", "Hub forgot your GitHub credential.");
  }));
  async function submitLink(resolve) {
    const form = $("git-link-form");
    if (!form.reportValidity()) return;
    await githubTask(async (check) => {
      const repo_url = $("git-link-repository").value.trim();
      const result = await json(`/git-repositories${resolve ? "/resolve" : ""}`, bodyOptions("POST", { repo_url })); check();
      $("image-job-kind").value = "git";
      $("image-job-repo").value = result.repo_url;
      $("image-job-revision").value = "";
      $("image-job-registered").checked = true;
      const status = resolve ? "Link access confirmed." : "Repository linked.";
      message("git-link-message", `${status} Clone directly: ${result.clone_url}. Enter a full commit SHA above to build.`);
    });
  }
  $("git-link-form").addEventListener("submit", (event) => {
    event.preventDefault();
    return submitLink(false);
  });
  $("git-link-resolve").addEventListener("click", () => submitLink(true));
  $("image-job-kind").addEventListener("change", controls);
  $("refresh-image-jobs").addEventListener("click", () => listJobs());
  window.Hub.onConnect.push(() => { controls(); return listJobs(); });
  window.Hub.onDisconnect.push(() => {
    window.clearTimeout(timer); requestVersion++;
    window.clearTimeout(retryTimer);
    pending = null; sending = false; quietRounds = 0; lastSeen = ""; retryAt = 0;
    githubChallenge = null; githubBusy = false; $("git-link-form").reset();
    if ($("image-job-registered").checked) {
      $("image-job-registered").checked = false;
      $("image-job-repo").value = "";
      $("image-job-revision").value = "";
    }
    message("git-link-message", "");
    $("image-job-list").replaceChildren(); message("image-job-message", ""); controls();
  });
  controls();
})();
