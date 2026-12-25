# ROD-13 — Add a public deployment profile for the research desk

`rod serve --profile public` selects the standalone BYOK desk with proxy-secret authentication, capped researcher enrollment, configured origins and retention choices, and the agent route disabled. The public HTTP adapter adds per-identity quotas, a response-size limit and security headers. The sidecar recipe shares the proxy's network namespace and the desk listens on loopback without a port mapping.

The browser guide, operator guide, retention table and threat model cover public operation. Offline tests exercise profile selection, proxy authentication, CSRF, role and key defaults, agent refusal, request and response caps, security headers and rate-limit rollover. The container recipe is checked statically.

The quota counts authenticated API traffic in fixed minute windows within one process. It resets on restart. The proxy owns TLS, sign-in, connection limits and aggregate traffic control.
