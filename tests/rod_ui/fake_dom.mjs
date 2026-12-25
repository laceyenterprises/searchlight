// A minimal document for running the desk's DOM builders under Node. Markup
// setters throw, so a test fails if any builder reaches for them.

class FakeNode {
  constructor(doc) {
    this.ownerDocument = doc;
    this.childNodes = [];
    this.parentNode = null;
  }

  appendChild(child) {
    if (!(child instanceof FakeNode)) throw new TypeError("appendChild needs a node");
    child.parentNode?.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }

  removeChild(child) {
    this.childNodes = this.childNodes.filter((node) => node !== child);
    child.parentNode = null;
    return child;
  }

  replaceChildren(...nodes) {
    for (const node of this.childNodes) node.parentNode = null;
    this.childNodes = [];
    for (const node of nodes) this.appendChild(typeof node === "string" ? this.ownerDocument.createTextNode(node) : node);
  }

  get textContent() {
    return this.childNodes.map((node) => node.textContent).join("");
  }

  set textContent(value) {
    this.replaceChildren();
    if (value !== "") this.appendChild(this.ownerDocument.createTextNode(String(value)));
  }
}

class FakeText extends FakeNode {
  constructor(doc, data) {
    super(doc);
    this.nodeType = 3;
    this.data = String(data);
  }

  get textContent() {
    return this.data;
  }

  set textContent(value) {
    this.data = String(value);
  }
}

const refuse = (name) => () => {
  throw new Error(`${name} is not allowed`);
};

export class FakeElement extends FakeNode {
  constructor(doc, tag) {
    super(doc);
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attributes = new Map();
    this.listeners = {};
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.selected = false;
    this.required = false;
    this.value = "";
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }

  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  addEventListener(type, listener) {
    (this.listeners[type] ??= []).push(listener);
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  get children() {
    return this.childNodes.filter((node) => node.nodeType === 1);
  }
}

for (const name of ["innerHTML", "outerHTML"]) {
  Object.defineProperty(FakeElement.prototype, name, { get: refuse(name), set: refuse(name) });
}
FakeElement.prototype.insertAdjacentHTML = refuse("insertAdjacentHTML");

export function createDocument() {
  const doc = {
    activeElement: null,
    createElement: (tag) => new FakeElement(doc, tag),
    createTextNode: (text) => new FakeText(doc, text),
    write: refuse("document.write"),
  };
  return doc;
}

export function elements(root) {
  const found = [];
  const visit = (node) => {
    if (node.nodeType === 1) found.push(node);
    for (const child of node.childNodes) visit(child);
  };
  for (const node of Array.isArray(root) ? root : [root]) if (node) visit(node);
  return found;
}

export function byId(root, id) {
  return elements(root).find((node) => node.getAttribute("id") === id) ?? null;
}
