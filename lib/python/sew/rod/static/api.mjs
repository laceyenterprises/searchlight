// Same-origin JSON calls to the desk. The page passes window.fetch and no
// base, so every request goes to the origin that served the page.

export class DeskError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function createClient({ fetch, base = "", headers = {} }) {
  async function call(method, path, body, { text = false } = {}) {
    const init = {
      method,
      headers: { Accept: "application/json", ...headers },
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(`${base}${path}`, init);
    } catch {
      throw new DeskError(0, "The desk could not be reached.");
    }
    const raw = await response.text();
    if (!response.ok) {
      let message = `The desk refused the request (HTTP ${response.status}).`;
      try {
        const parsed = JSON.parse(raw);
        if (typeof parsed?.error === "string") message = parsed.error;
      } catch {
        // Keep the generic message.
      }
      throw new DeskError(response.status, message);
    }
    return text ? raw : JSON.parse(raw);
  }
  return {
    get: (path, options) => call("GET", path, undefined, options),
    post: (path, body = {}) => call("POST", path, body),
    patch: (path, body = {}) => call("PATCH", path, body),
    del: (path, body = {}) => call("DELETE", path, body),
  };
}
