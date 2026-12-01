"use strict";

// The Hub owns report integrity, image authority and runtime admission. The browser only carries current intent.
(() => {
  const Hub = window.Hub;
  const { node, message, empty, action, json, bodyOptions, guard, report, connection, identity } = Hub;
  const $ = (id) => document.getElementById(id);
  const value = (id) => $(id).value.trim();
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const digest = /^sha256:[0-9a-f]{64}$/;
  const verdicts = new Set(["clean", "conflict", "incomplete"]);
  const pins = ["existing_image", "old_base", "new_base"].flatMap((role) => [`${role}_id`, `${role}_manifest_digest`]);
  const allowed = (capability) => identity()?.capabilities[capability] === true;
  const actions = ["migration-register", "native-create", "native-resume"];
  const consentControls = (prefix) => prefix === "migration-register" ? [prefix] : [prefix, `${prefix}-composition`];
  const pending = new Map();
  let selectedReport = null, launchImage = null, resumeInstance = null;
  let reportVersion = 0, imageVersion = 0, instanceVersion = 0;

  function clearConfirmations(keep = []) {
    for (const prefix of actions.flatMap(consentControls)) {
      if (!keep.includes(prefix)) $(`${prefix}-ack`).checked = false;
    }
  }
  function riskControl(prefix, required) {
    const checkbox = $(`${prefix}-ack`);
    checkbox.checked = false;
    checkbox.disabled = !required;
    checkbox.required = required;
    $(`${prefix}-risk`).hidden = !required;
  }
  for (const prefix of actions) {
    const form = $(`${prefix}-form`), controls = consentControls(prefix);
    form.addEventListener("focusin", () => clearConfirmations(controls));
    form.addEventListener("input", (event) => {
      clearConfirmations(controls.some((name) => event.target === $(`${name}-ack`)) ? controls : []);
    });
  }
  window.addEventListener("pageshow", () => clearConfirmations());
  Hub.clearMigrationConfirmations = clearConfirmations;

  function validRisk(summary) {
    return typeof summary?.report_id === "string" && uuid.test(summary.report_id)
      && typeof summary.report_digest === "string" && digest.test(summary.report_digest)
      && verdicts.has(summary.verdict) && verdicts.has(summary.comparison_verdict)
      && summary.requires_risk_acknowledgement === (summary.verdict !== "clean");
  }
  function riskBody(prefix, summary) {
    if (!summary) return {};
    if (!validRisk(summary)) throw new Error("This selection has no valid migration report binding.");
    const required = summary.requires_risk_acknowledgement;
    if (required && $(`${prefix}-ack`).checked !== true) {
      throw new Error("Use this action’s compatibility risk checkbox before submitting.");
    }
    return { report_digest: summary.report_digest, ...(required ? { acknowledge_compatibility_risk: true } : {}) };
  }
  function admitsComposition(summary) {
    return Hub.validCompositionSummary(summary) && summary.verdict !== "refused";
  }
  function compositionRiskBody(prefix, summary) {
    if (!summary) return {};
    if (!admitsComposition(summary)) throw new Error("This selection has no admissible composition report binding.");
    if (summary.verdict !== "acknowledgement-required") return {};
    if (!$(`${prefix}-composition-ack`).checked) {
      throw new Error("Use this action’s composition risk checkbox before submitting.");
    }
    return { composition_acknowledgement_digest: summary.acknowledgement_digest };
  }

  function facts(host, pairs) {
    const list = node("dl", "", "facts");
    for (const [label, text] of pairs) list.append(node("dt", label), node("dd", String(text ?? "Not reported")));
    host.append(list);
  }
  function os(value) { return value ? `${value.family} ${value.version}` : "Not reported"; }
  function showSummary(host, summary) {
    const section = node("div", "", "migration-summary");
    section.append(node("p", summary.statement), node("p", "A clean structure check is not a compatibility guarantee. Runtime verification is your responsibility."));
    facts(section, [
      ["Report ID", summary.report_id], ["Report digest", summary.report_digest],
      ["Comparison verdict", summary.comparison_verdict], ["Effective risk verdict", summary.verdict],
      ["Package-state conflicts (observed)", summary.package_state_conflict],
      ["Old base OS", os(summary.old_base_os)], ["Replacement base OS", os(summary.new_base_os)],
      ["OS release change", summary.os_release_changed === true ? "Yes" : summary.os_release_changed === false ? "No" : null],
      ["Reported coverage gaps", Array.isArray(summary.coverage) ? summary.coverage.length : null],
      ["Findings truncated", summary.findings_truncated === true ? "Yes" : summary.findings_truncated === false ? "No" : null],
    ]);
    if (summary.comparison_verdict === "incomplete") {
      section.append(node("p", "Comparison is incomplete. Zero observed findings do not rule out package-state or other conflicts."));
    }
    for (const [title, rows, format] of [
      ["Coverage limits", summary.coverage, (row) => `${row.role} #${row.index} (${row.layer}): ${row.reason}`],
      ["Inherited migration risk", summary.inherited_risks, (row) => `${row.role}: ${row.verdict} · publication ${row.publication_id} · manifest ${row.manifest_digest} · prior report ${row.report_digest}`],
    ]) {
      if (!Array.isArray(rows) || !rows.length) continue;
      const details = node("details", ""), list = node("ul", "");
      details.append(node("summary", `${title} (${rows.length})`), list);
      for (const row of rows) list.append(node("li", format(row)));
      section.append(details);
    }
    host.append(section);
  }
  function showOriginal(host, id, manifestDigest) {
    host.append(node("p", `Original publication ${id} · ${manifestDigest}. Registration leaves it unchanged, and existing read, pull and run rules still apply.`, "migration-summary"));
    host.append(action("Read original playbook", async () => {
      const version = connection();
      clearConfirmations();
      try { await Hub.inspectPublication(id); }
      catch (error) { report(version, "migration-report-message", error); }
    }));
  }
  Hub.showMigrationPublication = (host, summary) => {
    showSummary(host, summary);
    if (summary.original_image_id) showOriginal(host, summary.original_image_id, summary.original_image_manifest_digest);
    if (validRisk(summary)) host.append(action("Read structure report", () => loadReport(summary.report_id, summary.report_digest)));
  };

  function clearReport() {
    ++reportVersion;
    selectedReport = null;
    clearConfirmations();
    riskControl("migration-register", false);
    $("migration-register").hidden = true;
    $("migration-report").hidden = true;
    $("migration-report-summary").replaceChildren();
    message("migration-findings", "");
    message("migration-report-message", "");
    message("migration-register-message", "");
  }
  function showReport(result, expectedId, expectedDigest, expectedPins) {
    const data = result.report;
    const summary = {
      ...data, report_id: result.id, report_digest: result.report_digest, comparison_verdict: data?.verdict,
      verdict: result.effective_verdict, requires_risk_acknowledgement: result.requires_risk_acknowledgement,
      package_state_conflict: data?.counts?.package_state_conflict,
    };
    if (!validRisk(summary) || data.effective_risk_verdict !== result.effective_verdict || !data.counts || !Array.isArray(data.findings)
        || (expectedId && result.id !== expectedId) || (expectedDigest && result.report_digest !== expectedDigest)
        || pins.some((pin) => !(pin.endsWith("_digest") ? digest : uuid).test(result[pin]) || (expectedPins && result[pin] !== expectedPins[pin]))) {
      throw new Error("The result does not match the requested report and image pins.");
    }
    const entryKeys = ["kind", "mode", "uid", "gid", "xattrs", "size", "content", "link", "opaque"];
    const findings = data.findings.map((row) => {
      const location = `${row.severity}: ${row.code} · ${JSON.stringify(row.path)} · layer #${row.layer_index} (${row.layer})${row.package_state === true ? " · package state" : ""}`;
      const entries = [["old base", row.old], ["replacement base", row.new], ["kept layer", row.layer_entry]];
      return [location, ...entries.filter(([, entry]) => entry).map(([label, entry]) =>
        `  ${label}: ${JSON.stringify(entry, entryKeys)}`)].join("\n");
    });
    const host = $("migration-report-summary");
    facts(host, [
      ["Existing image", `${result.existing_image_id} · ${result.existing_image_manifest_digest}`],
      ["Old base", `${result.old_base_id} · ${result.old_base_manifest_digest}`],
      ["Replacement base", `${result.new_base_id} · ${result.new_base_manifest_digest}`],
      ["Existing image OS", os(data.existing_os)], ["Input comparison complete", data.inputs_complete === true ? "Yes" : "No"],
      ["Conflicts / incomplete / notices", `${data.counts.conflict} / ${data.counts.incomplete} / ${data.counts.notice}`],
    ]);
    showSummary(host, summary);
    showOriginal(host, result.existing_image_id, result.existing_image_manifest_digest);
    message("migration-findings", findings.join("\n\n") || "No findings reported for the compared paths.");
    selectedReport = summary;
    $("migration-report-id").value = result.id;
    $("migration-report").hidden = false;
    $("migration-register-form").action = `/v1/base-migrations/${result.id}/register`;
    $("migration-register").hidden = !allowed("upload");
    riskControl("migration-register", allowed("upload") && summary.requires_risk_acknowledgement);
    $("migration-report-heading").focus();
  }
  async function loadReport(id, expectedDigest, body, button) {
    if (!allowed("inventory") || button?.disabled) return;
    clearReport();
    const attempt = reportVersion, version = connection(), check = guard(version);
    $("migration-receipt").hidden = true;
    $("migration-receipt").replaceChildren();
    if (button) button.disabled = true;
    message("migration-report-message", body ? "Checking the three published images…" : "Reading the authorized structure report…");
    $("migration-load-heading").scrollIntoView({ block: "nearest" });
    try {
      if (!body && !uuid.test(id)) throw new Error("Enter a published migration report UUID.");
      const result = await (body
        ? json("/base-migrations/check", bodyOptions("POST", body))
        : json(`/base-migrations/${encodeURIComponent(id)}`));
      check();
      if (attempt !== reportVersion) return;
      showReport(result, id, expectedDigest, body);
      message("migration-report-message", "Structure report ready. It does not prove that the image runs.");
    } catch (error) {
      if (attempt === reportVersion) report(version, "migration-report-message", error);
    } finally {
      if (button && version === connection()) button.disabled = false;
    }
  }
  for (const id of ["migration-check-form", "migration-load-form"]) $(id).addEventListener("input", clearReport);
  $("migration-check-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const body = Object.fromEntries(pins.map((pin) => [pin, value(`migration-${pin.replaceAll("_", "-")}`).toLowerCase()]));
    if (pins.some((pin) => !(pin.endsWith("_digest") ? digest : uuid).test(body[pin]))) {
      clearReport();
      return message("migration-report-message", "Enter three publication UUIDs and their exact SHA-256 manifest digests.");
    }
    return loadReport(null, null, body, $("migration-check-submit"));
  });
  $("migration-load-form").addEventListener("submit", (event) => {
    event.preventDefault();
    return loadReport(value("migration-report-id").toLowerCase(), null, null, $("migration-load-submit"));
  });

  async function mutate(prefix, path, body, current, onAccepted) {
    const button = $(`${prefix}-submit`), target = `${prefix}-message`;
    if (!allowed("upload") || button.disabled) return;
    const version = connection(), check = guard(version);
    const fingerprint = JSON.stringify([path, body]);
    if (pending.get(prefix)?.fingerprint !== fingerprint) {
      pending.set(prefix, { fingerprint, id: window.crypto.randomUUID() });
    }
    const requestId = pending.get(prefix).id;
    clearConfirmations();
    button.disabled = true;
    message(target, "Submitting the explicit request…");
    try {
      const result = await json(path, bodyOptions("POST", { request_id: requestId, ...body }));
      check();
      pending.delete(prefix);
      if (current()) await onAccepted(result);
    } catch (error) {
      if (current()) report(version, target, error);
    } finally {
      if (version === connection()) button.disabled = false;
    }
  }
  $("migration-register-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const selected = selectedReport;
    if (!selected || !allowed("upload")) return;
    try {
      const body = { name: value("migration-name"), visibility: value("migration-visibility"), ...riskBody("migration-register", selected) };
      return mutate("migration-register", `/base-migrations/${selected.report_id}/register`, body, () => selectedReport === selected, (image) => {
        selectedReport = null;
        riskControl("migration-register", false);
        $("migration-register").hidden = true;
        message("migration-register-message", "A new immutable publication was registered. No instance was started. Check the structure again to register another.");
        const receipt = $("migration-receipt");
        receipt.replaceChildren(node("h4", "Registered migration"), node("p", `${image.name} · ${image.id} · ${image.manifest_digest}`, "migration-summary"));
        Hub.showMigrationPublication(receipt, image.migration);
        receipt.append(action("Review operator-native launch", () => Hub.selectNativeImage(image.id)));
        receipt.hidden = false;
      });
    } catch (error) { report(connection(), "migration-register-message", error); }
  });

  function clearLaunch() {
    ++imageVersion;
    launchImage = null;
    clearConfirmations();
    riskControl("native-create", false);
    riskControl("native-create-composition", false);
    $("native-create-form").hidden = true;
    $("native-image-summary").hidden = true;
    $("native-image-summary").replaceChildren();
    message("native-create-message", "");
  }
  async function loadLaunch(id) {
    if (!allowed("inventory")) return;
    clearLaunch();
    const attempt = imageVersion, version = connection(), check = guard(version);
    message("native-create-message", "Reading the exact published image…");
    try {
      if (!uuid.test(id)) throw new Error("Enter a published image UUID.");
      const image = await json(`/published-images/${encodeURIComponent(id)}`); check();
      if (attempt !== imageVersion) return;
      if (image.id !== id || !digest.test(image.manifest_digest) || (!image.migration && !image.composition)
        || (image.migration && !validRisk(image.migration)) || (image.composition && !admitsComposition(image.composition))) {
        throw new Error("This publication is not a managed migration or composition with a valid report binding.");
      }
      const summary = $("native-image-summary");
      summary.append(node("p", `${image.name} · ${image.id} · ${image.manifest_digest}`, "migration-summary"));
      if (image.migration) Hub.showMigrationPublication(summary, image.migration);
      if (image.composition) Hub.showCompositionPublication(summary, image.composition);
      summary.hidden = false;
      if (image.manifest.mode !== "oci-root" || image.manifest.platform !== "linux/amd64") {
        return message("native-create-message", "Operator-native launch requires linux/amd64 OCI-root.");
      }
      if (!allowed("upload")) return message("native-create-message", "Creating a native VM requires project write authority and a current operator grant.");
      launchImage = image;
      $("native-create-form").hidden = false;
      riskControl("native-create", image.migration?.requires_risk_acknowledgement === true);
      riskControl("native-create-composition", image.composition?.verdict === "acknowledgement-required");
      message("native-create-message", "");
    } catch (error) {
      if (attempt === imageVersion) report(version, "native-create-message", error);
    }
  }
  Hub.selectNativeImage = (id) => {
    $("native-image-id").value = id;
    $("native-migration").scrollIntoView({ block: "nearest" });
    return loadLaunch(id);
  };
  $("native-image-form").addEventListener("input", clearLaunch);
  $("native-image-form").addEventListener("submit", (event) => {
    event.preventDefault();
    return loadLaunch(value("native-image-id").toLowerCase());
  });
  $("native-create-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const image = launchImage;
    if (!image || !allowed("upload")) return;
    try {
      const command = $("native-create-command").value.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
      if (!command[0]) throw new Error("Enter the executable on the first command line.");
      const body = {
        image_id: image.id, name: value("native-create-name"), profile: value("native-create-profile"),
        phase: value("native-create-phase"), timeout: Number(value("native-create-timeout")),
        command, keep: $("native-create-keep").checked === true, restart_policy: "no",
        ...riskBody("native-create", image.migration), ...compositionRiskBody("native-create", image.composition),
      };
      return mutate("native-create", "/native-instances", body, () => launchImage === image, async (result) => {
        message("native-create-message", `Native VM ${result.name} accepted (${result.id}). Refresh its status below; acceptance does not prove compatibility.`);
        await listNative();
      });
    } catch (error) { report(connection(), "native-create-message", error); }
  });

  function clearResume() {
    resumeInstance = null;
    clearConfirmations();
    riskControl("native-resume", false);
    riskControl("native-resume-composition", false);
    $("native-resume-form").hidden = true;
    $("native-resume-summary").replaceChildren();
    message("native-resume-target", "");
    message("native-resume-message", "");
  }
  function selectResume(row) {
    clearResume();
    if (row.resume_eligible !== true || !allowed("upload")) return;
    if (row.migration && !validRisk(row.migration)) {
      return message("native-resume-message", "This instance has no valid migration report binding.");
    }
    if (row.composition && !admitsComposition(row.composition)) {
      return message("native-resume-message", "This instance has no admissible composition report binding.");
    }
    resumeInstance = row;
    message("native-resume-target", `${row.name} · instance ${row.id} · image ${row.image_id} · manifest ${row.manifest_digest}`);
    if (row.migration) Hub.showMigrationPublication($("native-resume-summary"), row.migration);
    if (row.composition) Hub.showCompositionPublication($("native-resume-summary"), row.composition);
    $("native-resume-form").action = `/v1/native-instances/${encodeURIComponent(row.id)}/resume`;
    $("native-resume-form").hidden = false;
    riskControl("native-resume", row.migration?.requires_risk_acknowledgement === true);
    riskControl("native-resume-composition", row.composition?.verdict === "acknowledgement-required");
    $("native-resume-form").scrollIntoView({ block: "nearest" });
  }
  async function listNative() {
    const host = $("native-instance-list");
    const attempt = ++instanceVersion, version = connection(), check = guard(version);
    clearResume();
    if (!allowed("inventory")) return empty(host, "This identity has no read authority for native instances.");
    empty(host, "Reading your native instances…");
    try {
      const rows = await json("/native-instances?limit=50"); check();
      if (attempt !== instanceVersion) return;
      if (!rows.length) return empty(host, "No operator-native instances for this identity.");
      host.replaceChildren();
      for (const row of rows) {
        const line = node("div", "", "row"), text = node("div", "", "row-main");
        text.append(node("strong", row.name), node("span", row.status, "status"), node("div", row.id, "meta"));
        if (row.error_code) text.append(node("div", row.error_code, "meta"));
        line.append(text);
        if (allowed("upload") && row.resume_eligible === true) line.append(action("Review native resume", () => selectResume(row)));
        host.append(line);
      }
    } catch (error) {
      if (attempt === instanceVersion && version === connection()) empty(host, error.message);
    }
  }
  $("native-refresh").addEventListener("click", listNative);
  $("native-resume-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const row = resumeInstance;
    if (!row || !allowed("upload")) return;
    try {
      const body = { ...riskBody("native-resume", row.migration), ...compositionRiskBody("native-resume", row.composition) };
      return mutate("native-resume", `/native-instances/${encodeURIComponent(row.id)}/resume`, body, () => resumeInstance === row, async () => {
        const refreshing = listNative();
        message("native-resume-message", `Resume accepted for ${row.name} (${row.id}). Refresh its status to check the outcome.`);
        await refreshing;
      });
    } catch (error) { report(connection(), "native-resume-message", error); }
  });

  Hub.onConnect.push(listNative);
  Hub.onDisconnect.push(() => {
    clearReport(); clearLaunch(); clearResume(); ++instanceVersion;
    pending.clear();
    for (const id of ["migration-check", "migration-load", "migration-register", "native-image", "native-create", "native-resume"]) {
      $(`${id}-form`).reset();
      $(`${id}-submit`).disabled = false;
    }
    $("migration-receipt").replaceChildren();
    $("migration-receipt").hidden = true;
    $("native-instance-list").replaceChildren();
  });
})();
