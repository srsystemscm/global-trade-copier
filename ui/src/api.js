async function request(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${options.method || "GET"} ${path} -> ${res.status}: ${text}`);
  }
  if (res.status === 204) return null;
  return res.json();
}

export const api = {
  getSlaves: () => request("/slaves"),
  // The WHOLE stored config. PATCH replaces it rather than merging,
  // so an editor must read it before it can safely write part of it.
  getSlave: (id) => request(`/slaves/${id}`),
  createSlave: (payload) => request("/slaves", { method: "POST", body: JSON.stringify(payload) }),
  patchSlave: (id, payload) => request(`/slaves/${id}`, { method: "PATCH", body: JSON.stringify(payload) }),
  deleteSlave: (id) => request(`/slaves/${id}`, { method: "DELETE" }),
  getTrades: (limit = 200, since = null) =>
    request(`/trades?limit=${limit}` + (since === null ? "" : `&since=${since}`)),
  getStatus: () => request("/status"),
  getConfig: () => request("/config"),
  patchConfig: (payload) => request("/config", { method: "PATCH", body: JSON.stringify(payload) }),
  getLogs: (lines = 200) => request(`/logs?lines=${lines}`),
  // A Portfolio Manager export, applied to one slave. DRY RUN BY
  // DEFAULT: an import replaces that slave's whole strategy selection,
  // so the screen asks what it would change before it changes anything.
  // See docs/portfolio-import.md.
  // `mode` is "replace" (the file IS this slave's book) or "add" (merge
  // it into what the slave already takes). Replace is the default here
  // as it is in the hub: a magic the file does not mention is one the
  // slave stops taking, and that is the reading that cannot quietly
  // leave a strategy running after it was taken out of the book.
  importPortfolio: (id, document, dryRun = true, mode = "replace") =>
    request(
      `/slaves/${id}/import/portfolio?dry_run=${dryRun ? "true" : "false"}&mode=${mode}`,
      { method: "POST", body: JSON.stringify(document) },
    ),
  // Taking it back off. DRY RUN BY DEFAULT like the import, because
  // removing a selection means the slave takes EVERY strategy again --
  // and because the import writes two keys, only one of which is
  // visible, so this is the only way to clear both together.
  removePortfolio: (id, dryRun = true) =>
    request(`/slaves/${id}/import/portfolio?dry_run=${dryRun ? "true" : "false"}`, {
      method: "DELETE",
    }),
  getRisk: () => request("/risk"),
  patchRisk: (payload) => request("/risk", { method: "PATCH", body: JSON.stringify(payload) }),
};
