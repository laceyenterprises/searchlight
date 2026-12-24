import assert from "node:assert/strict";
import test from "node:test";

import { link } from "../../lib/python/sew/rod/static/dom.mjs";
import { linkParts, safeHref } from "../../lib/python/sew/rod/static/links.mjs";
import { createDocument } from "./fake_dom.mjs";

test("only http and https URLs become anchors", () => {
  assert.equal(safeHref("https://example.org/a?b=1"), "https://example.org/a?b=1");
  assert.equal(safeHref("http://example.org"), "http://example.org/");
  assert.equal(safeHref("HTTPS://EXAMPLE.ORG/x"), "https://example.org/x");
  for (const value of [
    'javascript:alert("x")',
    " JavaScript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "file:///etc/passwd",
    "vbscript:msgbox(1)",
    "mailto:someone@example.org",
    "ftp://example.org/file",
    "blob:https://example.org/id",
    "/relative/path",
    "//example.org/protocol-relative",
    "example.org",
    "",
    null,
    undefined,
    42,
    { href: "https://example.org" },
  ]) {
    assert.equal(safeHref(value), null, String(value));
    assert.equal(linkParts(value).anchor, false, String(value));
  }
});

test("link parts keep the original text and add rel", () => {
  assert.deepEqual(linkParts("https://example.org/<b>"), {
    anchor: true,
    href: "https://example.org/%3Cb%3E",
    rel: "noopener noreferrer",
    text: "https://example.org/<b>",
  });
  assert.deepEqual(linkParts("javascript:alert(1)"), { anchor: false, text: "javascript:alert(1)" });
});

test("the DOM link builder makes text for every other scheme", () => {
  const doc = createDocument();
  const anchor = link(doc, "https://example.org/page", "Title <img src=x onerror=alert(1)>");
  assert.equal(anchor.tagName, "A");
  assert.equal(anchor.getAttribute("href"), "https://example.org/page");
  assert.equal(anchor.getAttribute("rel"), "noopener noreferrer");
  assert.equal(anchor.textContent, "Title <img src=x onerror=alert(1)>");
  assert.equal(anchor.children.length, 0);
  const text = link(doc, "javascript:alert(1)");
  assert.equal(text.nodeType, 3);
  assert.equal(text.textContent, "javascript:alert(1)");
});
