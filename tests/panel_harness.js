// Runs the script of `ui.html` on a minimal fake page, calls one handler and prints what the user sees.
// Usage: node panel_harness.js <ui.html> '{"handler": "refreshAll", "answers": {"/api/notebooks": {...}}}'
"use strict";

const fs = require("node:fs");
const vm = require("node:vm");

const [uiPath, rawScenario] = process.argv.slice(2);
const {
  handler,
  answers = {},
  ticked = ["README.md"],
  workspaceUris,
  nextWorkspaceUris,
  selectAllChecked,
  engineSelectValue,
  attached: attachedOverride,
} = JSON.parse(rawScenario);
const attached = attachedOverride === undefined ? { notebook_id: "nb-1", title: "Specs" } : attachedOverride;
const defaults = {
  "/api/status": { status: "ok", attached_notebook: attached, workspace_docs: ["README.md"] },
};

class FakeElement {
  constructor() {
    Object.assign(this, {
      value: "",
      textContent: "",
      className: "",
      children: [],
      checked: false,
      indeterminate: false,
      disabled: false,
      title: "",
    });
    Object.assign(this, { style: {}, dataset: {} });
  }
  set innerHTML(_html) {
    this.children = [];
  }
  appendChild(child) {
    this.children.push(child);
  }
  querySelectorAll() {
    return ticked.map((value) => ({ value }));
  }
  getAttribute() {
    return null;
  }
  setAttribute() {}
  addEventListener() {}
}

const elements = {};
const byId = (id) => (elements[id] ??= new FakeElement());
const requests = [];
const requestsWithQuery = [];
const bodies = [];
const workspaceListeners = [];

const sidecarBridge =
  workspaceUris !== undefined || nextWorkspaceUris !== undefined
    ? {
        getWorkspaceUris: async () => (Array.isArray(workspaceUris) ? workspaceUris : []),
        onWorkspaceChange: (listener) => {
          workspaceListeners.push(listener);
          return () => {};
        },
      }
    : undefined;

const page = vm.createContext({
  URL,
  URLSearchParams,
  setTimeout,
  clearTimeout,
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  document: {
    documentElement: new FakeElement(),
    getElementById: byId,
    createElement: () => new FakeElement(),
    addEventListener() {},
  },
  window: {
    location: { href: "http://127.0.0.1/ui.html", search: "" },
    ...(sidecarBridge ? { sidecar: sidecarBridge } : {}),
    fetch: async (url, options = {}) => {
      const route = url.split("?")[0];
      requests.push(route);
      requestsWithQuery.push(url);
      bodies.push(options.body ? JSON.parse(options.body) : null);
      const data = answers[route] ?? defaults[route] ?? { status: "ok" };
      return { ok: true, status: 200, json: async () => data };
    },
  },
});

const script = fs.readFileSync(uiPath, "utf-8").match(/<script>([\s\S]*?)<\/script>/)[1];
const start = vm.runInContext(
  `${script}\n;(attached) => { state.attachedNotebook = attached; return ${handler}(); }`,
  page
);

byId("create-notebook-input").value = "New notebook";
if (typeof selectAllChecked === "boolean") {
  byId("select-all-sources").checked = selectAllChecked;
}
if (engineSelectValue !== undefined) {
  byId("engine-select").value = engineSelectValue;
}

function collectCheckedSources(node, out = []) {
  if (!node || !Array.isArray(node.children)) return out;
  for (const child of node.children) {
    if (child.className === "checkbox-custom" && child.checked) {
      out.push(child.value);
    }
    collectCheckedSources(child, out);
  }
  return out;
}

start(attached).then(async () => {
  if (Array.isArray(nextWorkspaceUris) && workspaceListeners.length > 0) {
    for (const listener of workspaceListeners) {
      listener(nextWorkspaceUris);
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  const toast = byId("status-toast");
  const text = (id) => byId(id).children.map((child) => child.textContent).join(" ");
  console.log(
    JSON.stringify({
      toast: toast.textContent,
      toastClass: toast.className,
      notebooks: text("notebook-select"),
      sources: text("sources-list"),
      artifacts: text("artifacts-list"),
      requests,
      requestsWithQuery,
      bodies,
      workspaceName: byId("active-workspace-name").textContent,
      bindingBadge: byId("binding-status-badge").textContent,
      detachDisplay: byId("detach-notebook-btn").style.display || "",
      activeIdText: byId("active-notebook-id").textContent,
      activeFilterHint: byId("active-filter-hint").textContent,
      selectAllChecked: byId("select-all-sources").checked,
      selectAllIndeterminate: byId("select-all-sources").indeterminate,
      checkedSources: collectCheckedSources(byId("sources-list")),
      engineSelectValue: byId("engine-select").value,
      rpcBadge: byId("rpc-engine-badge").textContent,
      rpcSub: byId("rpc-engine-sub").textContent,
    })
  );
});
