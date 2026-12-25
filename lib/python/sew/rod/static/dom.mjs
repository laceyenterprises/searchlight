// The only way the page builds markup: elements, attributes from code
// constants, and text nodes. Values from the desk never become markup.

import { linkParts } from "./links.mjs";

const PROPERTIES = new Set(["checked", "disabled", "hidden", "selected", "required", "value"]);
// Event handlers, inline style and URLs are never set from attributes here.
const REFUSED = /^(on|style$|href$|src$|srcdoc$|action$|formaction$)/i;

export function append(doc, node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "object" ? child : doc.createTextNode(String(child)));
  }
  return node;
}

export function h(doc, tag, props = {}, ...children) {
  const node = doc.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined) continue;
    if (key === "text") node.textContent = String(value);
    else if (key === "on") {
      for (const [event, handler] of Object.entries(value)) node.addEventListener(event, handler);
    } else if (PROPERTIES.has(key)) node[key] = key === "value" ? String(value) : value === true;
    else if (REFUSED.test(key)) throw new Error(`Refusing to set ${key} from markup helpers.`);
    else if (value !== false) node.setAttribute(key, value === true ? "" : String(value));
  }
  return append(doc, node, children);
}

// An anchor for an http or https URL, otherwise a text node.
export function link(doc, value, text = null) {
  const parts = linkParts(value);
  const shown = text ?? parts.text;
  if (!parts.anchor) return doc.createTextNode(shown);
  const anchor = doc.createElement("a");
  anchor.setAttribute("href", parts.href);
  anchor.setAttribute("rel", parts.rel);
  anchor.textContent = shown;
  return anchor;
}

export function replace(doc, node, ...children) {
  node.replaceChildren();
  return append(doc, node, children);
}
