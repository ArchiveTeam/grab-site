// A small DOM stand-in: enough for the dashboard modules to run under node --test.
// It tracks classes and child elements, so tests can see which log windows are
// visible and which job each card belongs to.

export function makeEl(tag = "div") {
  const classes = new Set();
  const node = {
    tag,
    children: [],
    parent: null,
    classes,
    style: {},
    dataset: {},
    textContent: "",
    title: "",
    value: "",
    scrollTop: 0,
    classList: {
      toggle(name, force) {
        const on = force ?? !classes.has(name);
        if (on) classes.add(name);
        else classes.delete(name);
        return on;
      },
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    listeners: {},
    addEventListener(type, listener) {
      (node.listeners[type] ??= []).push(listener);
    },
    click() {
      for (const listener of node.listeners.click ?? []) listener({ currentTarget: node });
    },
    setAttribute() {},
    removeAttribute() {},
    focus() {},
    select() {},
    matches() { return false; },
    closest() { return null; },
    append(...kids) {
      for (const kid of kids) {
        if (kid == null) continue;
        if (typeof kid === "object") {
          kid.parent = node;
        }
        node.children.push(kid);
      }
    },
    insertBefore(child, ref) {
      child.parent = node;
      const i = ref ? node.children.indexOf(ref) : -1;
      if (i < 0) node.children.push(child);
      else node.children.splice(i, 0, child);
    },
    remove() {
      if (node.parent) node.parent.children = node.parent.children.filter((c) => c !== node);
    },
    replaceChildren(...kids) {
      node.children = [];
      node.append(...kids);
    },
    get firstElementChild() {
      return node.children[0] ?? null;
    },
  };
  return node;
}

export function installGlobals() {
  globalThis.document = {
    createElement: (tag) => makeEl(tag),
    querySelector: () => makeEl(),
    getElementById: () => makeEl(),
    addEventListener() {},
    documentElement: { clientHeight: 1000 },
    body: makeEl("body"),
  };
  Object.defineProperty(globalThis, "navigator", {
    value: { userAgent: "node-test" },
    configurable: true,
  });
  globalThis.location = { search: "", host: "localhost", protocol: "http:" };
}
