// Runs the script of `ui.html` on a minimal fake page, calls one handler and prints what the user sees.
// Usage: node panel_harness.js <ui.html> '{"handler": "refreshAll", "answers": {"/api/notebooks": {...}}}'
"use strict";

const fs = require("node:fs");
const vm = require("node:vm");

const [uiPath, rawScenario] = process.argv.slice(2);
const { handler, answers, ticked = ["README.md"] } = JSON.parse(rawScenario);
const attached = { notebook_id: "nb-1", title: "Specs" };
const defaults = {
  "/api/status": { status: "ok", attached_notebook: attached, workspace_docs: ["README.md"] },
};

class FakeElement {
  constructor() {
    Object.assign(this, { value: "", textContent: "", className: "", children: [] });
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

const page = vm.createContext({
  URL,
  URLSearchParams,
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  document: {
    documentElement: new FakeElement(),
    getElementById: byId,
    createElement: () => new FakeElement(),
    addEventListener() {},
  },
  window: {
    location: { href: "http://127.0.0.1/ui.html", search: "" },
    fetch: async (url) => {
      const route = url.split("?")[0];
      requests.push(route);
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
start(attached).then(() => {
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
    })
  );
});
