// The link filter. Only absolute http and https URLs become anchors; every
// other value, including javascript:, data: and file: URLs, stays plain text.

export const LINK_REL = "noopener noreferrer";

export function safeHref(value) {
  if (typeof value !== "string") return null;
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
}

export function linkParts(value) {
  const text = value === null || value === undefined ? "" : String(value);
  const href = safeHref(text);
  return href ? { anchor: true, href, rel: LINK_REL, text } : { anchor: false, text };
}
