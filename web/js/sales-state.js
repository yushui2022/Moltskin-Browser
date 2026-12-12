/* In-memory only. Customer messages and notes must not survive a panel reload. */
class SalesDrafts {
  #entries = new Map();
  #epoch = 0;
  #current = null;
  #requests = new Map();

  bind(leadId, profileId) {
    const key = JSON.stringify([leadId || "", profileId || ""]);
    if (this.#current?.key === key) return false;
    this.#epoch++;
    this.#requests.clear();
    if (!this.#entries.has(key)) this.#entries.set(key, { key, leadId, text: "", log: "", offer: "" });
    this.#current = this.#entries.get(key);
    return true;
  }

  get draft() { return this.#current; }

  // Invalidate late results even after A → B → A. Separate kinds can run concurrently.
  ticket(kind) {
    const epoch = this.#epoch;
    if (!kind) return () => epoch === this.#epoch;
    const id = Symbol(kind);
    this.#requests.set(kind, id);
    return () => epoch === this.#epoch && this.#requests.get(kind) === id;
  }

  forget(leadId) {
    for (const [key, value] of this.#entries) {
      if (value.leadId === leadId) this.#entries.delete(key);
    }
    if (this.#current?.leadId === leadId) {
      this.#current = null;
      this.#epoch++;
    }
  }
}

// The outreach queue uses the complete overview, independent of the inbox filters.
function salesInbox(items, { query = "", channel = "", profile = "", rhythm = "" }) {
  const needle = query.trim().toLowerCase();
  const matches = items.filter((it) => {
    if ((channel && it.channel !== channel) || (profile && it.profile_id !== profile)) return false;
    return !needle || [it.name, it.company, it.role_title, it.social_handle, it.email, it.whatsapp,
      it.phone, it.country, it.profile_name, it.owner, it.last_message_snippet, it.notes,
      ...(it.tags || []), ...(it.signal_reasons || [])].join(" ").toLowerCase().includes(needle);
  });
  const counts = { total: matches.length, needs_reply: 0, followup_48h: 0, pending_icebreak: 0 };
  for (const it of matches) {
    if (it.needs_reply) counts.needs_reply++;
    if (it.followup_48h) counts.followup_48h++;
    if (it.pending_icebreak) counts.pending_icebreak++;
  }
  return { counts, items: rhythm ? matches.filter((it) => it[rhythm]) : matches };
}
