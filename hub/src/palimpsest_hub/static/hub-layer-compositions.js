"use strict";

(() => {
  const Hub = window.Hub;
  const { node, action, message, json, bodyOptions, guard, report, identity, connection } = Hub;
  const $ = (id) => document.getElementById(`composition-${id}`);
  const say = (id, text) => message(`composition-${id}`, text);
  const errorAt = (version, id, error) => report(version, `composition-${id}`, error);
  const can = (capability) => identity()?.capabilities[capability] === true;
  const digest = /^sha256:[0-9a-f]{64}$/;
  const verdicts = new Set(["clean", "acknowledgement-required", "refused"]);
  const pageSize = 200;
  const publications = new Map(), candidates = new Map(), order = [];
  let offset = 0, catalogVersion = 0, reportVersion = 0, preview = null, pending = null;

  function facts(host, pairs) {
    const list = node("dl", "", "facts");
    for (const [label, value] of pairs) list.append(node("dt", label), node("dd", String(value ?? "Not reported")));
    host.append(list);
  }
  function title(image) { return `${image.name} · ${image.id} · ${image.manifest_digest}`; }
  function orderedList(digests) {
    const list = node("ol", "", "layers");
    for (const value of digests) list.append(node("li", value));
    return list;
  }
  function validSummary(summary) {
    return !!summary && digest.test(summary.report_digest) && verdicts.has(summary.verdict)
      && Array.isArray(summary.ordered_digests) && summary.ordered_digests.length > 0
      && summary.ordered_digests.every((value) => digest.test(value))
      && (summary.verdict === "acknowledgement-required" ? digest.test(summary.acknowledgement_digest) : summary.acknowledgement_digest === null);
  }
  Hub.validCompositionSummary = validSummary;
  Hub.showCompositionPublication = (host, summary) => {
    const box = node("div", "", "composition-summary");
    box.append(node("h4", "Layer composition"));
    if (!validSummary(summary)) box.append(node("p", "No valid composition report binding is available."));
    else {
      facts(box, [["Verdict", summary.verdict], ["Report digest", summary.report_digest]]);
      box.append(node("p", "Contributing layers, lowest first"), orderedList(summary.ordered_digests));
      if (summary.verdict === "acknowledgement-required") {
        box.append(
          node("p", "Later layers may overwrite or delete earlier content. Selected layers may rely on omitted parents."),
          node("p", "The topmost layer touching a package database path wins; lower package metadata is not merged or reconciled."),
        );
      }
      box.append(node("p", "Distribution ABI, kernel/device compatibility, and runtime behavior are not verified."));
    }
    host.append(box);
  };

  const usable = (image) => image.manifest?.mode === "oci-root" && !image.migration && !image.composition;
  const pin = (image) => ({ id: image.id, digest: image.manifest_digest });
  function fill(select, placeholder, entries) {
    const kept = select.value;
    select.replaceChildren(...[["", placeholder], ...entries].map(([value, text]) => {
      const option = node("option", text);
      option.value = value;
      return option;
    }));
    select.value = entries.some(([value]) => value === kept) ? kept : "";
  }
  function fillLayers() {
    candidates.clear();
    const base = publications.get($("base").value);
    if (base) {
      const stack = base.manifest.layers;
      for (const image of publications.values()) {
        const layers = image.manifest.layers;
        if (image.id === base.id || !usable(image) || layers.length <= stack.length
          || !stack.every((layer, index) => layer.id === layers[index].id && layer.digest === layers[index].digest)) continue;
        for (const layer of layers.slice(stack.length)) {
          if (order.some((item) => item.pin.layer_digest === layer.digest)) continue;
          candidates.set(`${image.id}/${layer.digest}`, {
            pin: { ...pin(image), layer_digest: layer.digest }, label: `${image.name} · ${layer.digest} · ${image.id}`,
          });
        }
      }
    }
    fill($("layer"), base ? "Choose a layer" : "Choose a base first", [...candidates].map(([value, item]) => [value, item.label]));
    $("layer").disabled = candidates.size === 0;
    $("add").disabled = !candidates.has($("layer").value);
  }
  function clearPreview() {
    ++reportVersion;
    preview = null;
    $("report").hidden = true;
    $("summary").replaceChildren();
    $("findings").replaceChildren();
    $("create-form").hidden = true;
    $("create-risk").hidden = true;
    $("create-ack").disabled = true;
    $("create-ack").required = false;
    $("create-ack").checked = false;
    $("receipt").hidden = true;
    $("receipt").replaceChildren();
    say("check-message", "");
    say("create-message", "");
  }
  function clearOrder() {
    order.length = 0;
    $("order").replaceChildren();
    say("order-message", "");
    clearPreview();
  }
  function markOrder() {
    order.forEach((item, index) => {
      item.up.setAttribute("aria-disabled", String(index === 0));
      item.down.setAttribute("aria-disabled", String(index === order.length - 1));
    });
  }
  function move(item, by, control) {
    const index = order.indexOf(item), to = index + by;
    if (index < 0 || !order[to]) return;
    const host = $("order"), target = order[by < 0 ? to : to + 1]?.row ?? null;
    [order[index], order[to]] = [order[to], order[index]];
    if (host.moveBefore) host.moveBefore(item.row, target);
    else {
      const hadFocus = document.activeElement === control;
      host.insertBefore(item.row, target);
      if (hadFocus) control.focus();
    }
    markOrder();
    clearPreview();
    say("order-message", `Moved ${item.label} to position ${to + 1} of ${order.length}.`);
  }
  function add() {
    const candidate = candidates.get($("layer").value);
    if (!candidate) return;
    const item = { ...candidate, row: node("li", "") };
    const controls = node("div", "", "actions");
    item.up = action("Move up", () => move(item, -1, item.up));
    item.down = action("Move down", () => move(item, 1, item.down));
    const remove = action("Remove", () => {
      order.splice(order.indexOf(item), 1);
      item.row.remove();
      markOrder();
      clearPreview();
      fillLayers();
      $("layer").focus();
      say("order-message", `Removed ${item.label}. ${order.length} layers selected.`);
    });
    for (const [button, verb] of [[item.up, "Move up"], [item.down, "Move down"], [remove, "Remove"]]) {
      button.setAttribute("aria-label", `${verb}: ${item.label}`);
      controls.append(button);
    }
    item.row.append(node("code", item.label), controls);
    order.push(item);
    $("order").append(item.row);
    markOrder();
    clearPreview();
    fillLayers();
    if (!$("layer").disabled) $("layer").focus();
    else item.up.focus();
    say("order-message", `Added ${item.label} at position ${order.length}.`);
  }

  async function loadCatalog(reset) {
    if (!can("inventory") || $("refresh").disabled) return;
    const version = connection(), check = guard(version), attempt = ++catalogVersion;
    if (reset) {
      offset = 0;
      publications.clear();
      clearOrder();
      fill($("base"), "Choose a base publication", []);
      fillLayers();
      $("more").hidden = true;
    }
    $("refresh").disabled = $("more").disabled = true;
    try {
      const { items } = await json(`/published-images?limit=${pageSize}&offset=${offset}`);
      check();
      for (const image of items) if (usable(image)) publications.set(image.id, image);
      offset += items.length;
      fill($("base"), "Choose a base publication", [...publications.values()].map((image) => [image.id, title(image)]));
      fillLayers();
      $("more").hidden = items.length < pageSize;
      say("catalog-message", publications.size ? `${publications.size} candidate publications loaded.` : "No usable OCI-root publications loaded.");
    } catch (error) {
      errorAt(version, "catalog-message", error);
    } finally {
      if (attempt === catalogVersion) $("refresh").disabled = $("more").disabled = false;
    }
  }

  function showReport(body, result) {
    const { report: data, report_digest, acknowledgement_digest } = result;
    const summary = { verdict: data?.verdict, ordered_digests: data?.ordered_digests, report_digest, acknowledgement_digest };
    if (!validSummary(summary) || summary.ordered_digests.length !== body.layers.length
      || !body.layers.every((layer, index) => layer.layer_digest === summary.ordered_digests[index])
      || data.base?.digest !== body.base.digest || !data.stages || !Array.isArray(data.findings)) {
      throw new Error("The result does not match the ordered composition request.");
    }
    const host = $("summary"), findings = $("findings");
    Hub.showCompositionPublication(host, summary);
    facts(host, [
      ["Base publication", `${body.base.id} · ${body.base.digest}`],
      ["Base platform", data.base.arch], ["Base OS", [data.base.os_family, data.base.os_release].filter(Boolean).join(" ")],
      ["Inherited audience", data.audience?.visibility], ["Structure", data.stages.structure], ["Filesystem", data.stages.filesystem],
      ["Distribution ABI", data.stages.distribution_abi], ["Kernel/device", data.stages.kernel_device], ["Smoke test", data.stages.smoke_test],
      ["Refusals", data.refusal_count], ["Acknowledgements required", data.acknowledgement_count],
      ["Package-state conflicts", data.package_state_conflict_count], ["All findings digest", data.all_findings_digest],
    ]);
    const policy = node("p", data.package_state_policy);
    policy.id = "composition-package-policy";
    host.append(policy);
    if (data.findings_truncated) host.append(node("p", "The Hub retained only part of the findings. Totals include all findings."));
    for (const row of data.findings) {
      const detail = [row.severity, row.code, row.path, row.entry_kind,
        row.layer_index == null ? null : `position ${row.layer_index + 1}`, row.layer,
        row.related_layer ? `related layer ${row.related_layer}` : null,
        row.earlier_path ? `earlier path ${row.earlier_path}` : null, row.earlier_kind,
        row.package_state_prefix ? `package state ${row.package_state_prefix}` : null];
      findings.append(node("li", detail.filter(Boolean).join(" · ")));
    }
    if (!data.findings.length) findings.append(node("li", "No findings reported."));
    $("report").hidden = false;
    say("check-message", `Composition verdict: ${summary.verdict}.`);
    if (summary.verdict === "refused" || !can("upload")) return;
    preview = { body, summary };
    const risky = summary.verdict === "acknowledgement-required";
    $("create-form").hidden = false;
    $("create-risk").hidden = !risky;
    $("create-ack").disabled = !risky;
    $("create-ack").required = risky;
  }

  $("base").addEventListener("change", () => { clearOrder(); fillLayers(); });
  $("layer").addEventListener("change", () => { $("add").disabled = !candidates.has($("layer").value); });
  $("add").addEventListener("click", add);
  $("refresh").addEventListener("click", () => loadCatalog(true));
  $("more").addEventListener("click", () => loadCatalog(false));
  $("check-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("check-submit"), base = publications.get($("base").value);
    if (!can("inventory") || button.disabled) return;
    clearPreview();
    if (!base || !order.length) return say("check-message", "Choose a base publication and add at least one layer.");
    const body = { base: pin(base), layers: order.map((item) => item.pin) };
    const version = connection(), check = guard(version), attempt = reportVersion;
    button.disabled = true;
    say("check-message", "Checking recorded ancestry and layer contents…");
    try {
      const result = await json("/layer-compositions/check", bodyOptions("POST", body));
      check();
      if (attempt === reportVersion) showReport(body, result);
    } catch (error) {
      if (attempt === reportVersion) errorAt(version, "check-message", error);
    } finally {
      if (version === connection()) button.disabled = false;
    }
  });

  $("name").addEventListener("input", () => { $("create-ack").checked = false; });
  window.addEventListener("pageshow", () => { $("create-ack").checked = false; });
  $("create-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("create-submit"), selected = preview;
    if (!can("upload") || !selected || button.disabled) return;
    const { report_digest, acknowledgement_digest } = selected.summary;
    if (acknowledgement_digest && !$("create-ack").checked) return say("create-message", "Accept the composition risk explicitly before publishing.");
    const name = $("name").value.trim();
    if (!name) return say("create-message", "Enter a name for the new image.");
    const body = { ...selected.body, name, report_digest, ...(acknowledgement_digest ? { acknowledgement_digest } : {}) };
    const fingerprint = JSON.stringify(body);
    if (pending?.fingerprint !== fingerprint) pending = { fingerprint, id: window.crypto.randomUUID() };
    $("create-ack").checked = false;
    say("create-message", "Publishing the checked composition…");
    button.disabled = true;
    const version = connection(), check = guard(version);
    try {
      const image = await json("/layer-compositions", bodyOptions("POST", { request_id: pending.id, ...body }));
      check();
      pending = null;
      if (preview !== selected) return;
      preview = null;
      $("create-form").hidden = true;
      const host = $("receipt");
      host.replaceChildren(node("h3", "Published composition"), node("p", title(image), "composition-summary"));
      Hub.showCompositionPublication(host, image.composition);
      host.append(action("Read published playbook", async () => {
        const current = connection();
        try { await Hub.inspectPublication(image.id); }
        catch (error) { errorAt(current, "create-message", error); }
      }));
      if (image.manifest?.platform === "linux/amd64") host.append(action("Review operator-native launch", () => Hub.selectNativeImage(image.id)));
      host.hidden = false;
      say("create-message", "Published a new immutable composition. No VM was started.");
    } catch (error) {
      if (preview === selected) errorAt(version, "create-message", error);
    } finally {
      if (version === connection()) button.disabled = false;
    }
  });

  Hub.onConnect.push(() => loadCatalog(true));
  Hub.onDisconnect.push(() => {
    ++catalogVersion;
    offset = 0;
    publications.clear();
    clearOrder();
    fill($("base"), "Choose a base publication", []);
    fillLayers();
    $("create-form").reset();
    $("more").hidden = true;
    pending = null;
    for (const id of ["refresh", "more", "check-submit", "create-submit"]) $(id).disabled = false;
    say("catalog-message", "");
  });
})();
