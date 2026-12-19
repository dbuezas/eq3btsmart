/*
 * eq3-schedule-card: the weekly schedule of an eQ-3 thermostat, to see and to edit. Served and
 * registered by the dbuezas_eq3btsmart integration: nothing to install. Works on eQ-3's firmware too.
 *
 *   type: custom:eq3-schedule-card
 *   entity: climate.living_thermostat
 *
 * Editing changes nothing on the thermostat until Save, as in the 2.0x firmware's web app: a week
 * being rearranged should not be written half-done to a radiator on every tap. The thermostat's
 * week (`saved`) and the one on screen (`week`) are the only state; "changed" is derived from them.
 *
 * Opening the card does not connect to the thermostat: it shows the week Home Assistant last read
 * or saved. Only "Read from the thermostat" and "Save" use Bluetooth.
 */
const DOMAIN = "dbuezas_eq3btsmart";
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_NAMES = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
const MAX_PERIODS = 7; // the thermostat stores seven (temperature, until) pairs a day
const STEP = 10; // minutes: the thermostat's time grid
const END = 1440;
const TEMP_MIN = 4.5, TEMP_MAX = 30; // 4.5 is "off" and 30 "on", as on the thermostat

const toMin = (hhmm) => { const [h, m] = hhmm.split(":").map(Number); return h * 60 + m; };
const toHHMM = (min) => `${String(Math.floor(min / 60)).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
const clone = (x) => JSON.parse(JSON.stringify(x));
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// 5 °C blue to 29.5 °C red, through the middle at about 18 °C.
function tempColor(t) {
  const x = Math.max(0, Math.min(1, (t - 12) / 12));
  return `hsl(${Math.round(220 - 220 * x)}, 70%, ${Math.round(52 - 8 * x)}%)`;
}

const STYLE = `
  ha-card { padding: 12px; }
  .head { display: flex; align-items: center; gap: 8px; margin: 0 4px 8px; }
  .name { flex: 1; font-size: 1.1em; color: var(--primary-text-color); }
  .status { font-size: .85em; color: var(--secondary-text-color); }
  .week { display: grid; gap: 6px; }
  .day { display: grid; grid-template-columns: 2.6em 1fr; align-items: center; gap: 8px; cursor: pointer;
    border-radius: 8px; padding: 2px 4px; }
  .day.sel { background: var(--secondary-background-color); }
  .day .label { font-weight: 600; color: var(--primary-text-color); }
  .bar { position: relative; height: 26px; border-radius: 6px; overflow: hidden; background: var(--divider-color); }
  .bar .p { position: absolute; top: 0; bottom: 0; display: flex; align-items: center; justify-content: center;
    font-size: .78em; color: #fff; overflow: hidden; white-space: nowrap; border-right: 1px solid rgba(0,0,0,.25); }
  .ticks { display: grid; grid-template-columns: 2.6em 1fr; gap: 8px; padding: 0 4px; font-size: .72em;
    color: var(--secondary-text-color); }
  .ticks div:last-child { display: flex; justify-content: space-between; }
  .editor { margin-top: 12px; padding: 10px; border-radius: 10px; background: var(--secondary-background-color); }
  .editor h3 { margin: 0 0 8px; font-size: 1em; }
  .period { display: grid; grid-template-columns: 4.2em 1fr 6.5em 2.2em; align-items: center; gap: 8px; margin: 6px 0; }
  .period .from { color: var(--secondary-text-color); font-size: .9em; }
  input { font: inherit; padding: 6px; border-radius: 6px; border: 1px solid var(--divider-color);
    background: var(--card-background-color); color: var(--primary-text-color); min-width: 0; }
  input[type=number] { width: 100%; box-sizing: border-box; }
  button { font: inherit; padding: 6px 12px; border-radius: 8px; border: 1px solid var(--divider-color);
    background: var(--card-background-color); color: var(--primary-text-color); cursor: pointer; }
  button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  button:disabled { opacity: .45; cursor: default; }
  button.icon { padding: 4px 0; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
  .copy label { display: inline-flex; align-items: center; gap: 3px; margin-right: 8px; font-size: .9em; }
  .actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 12px; }
  .msg { margin: 8px 4px 0; font-size: .85em; color: var(--secondary-text-color); }
  .msg.error { color: var(--error-color); }
`;

class Eq3ScheduleCard extends HTMLElement {
  static getConfigForm() {
    return { schema: [
      { name: "entity", required: true, selector: { entity: { domain: "climate", integration: DOMAIN } } },
      { name: "name", selector: { text: {} } },
    ] };
  }

  static getStubConfig(hass) {
    const entity = Object.values(hass.entities || {}).find((e) => e.platform === DOMAIN && e.entity_id.startsWith("climate."));
    return { entity: entity ? entity.entity_id : "" };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Choose the thermostat's climate entity");
    const changed = !this._config || this._config.entity !== config.entity;
    this._config = config;
    if (changed) { this._saved = null; this._week = null; this._loaded = null; this._msg = null; this._error = null; }
    this._renderAll();
    this._load();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) { this._renderAll(); this._load(); }
  }

  // The week may have changed elsewhere (the set_schedule action, the Fetch Schedule button, another
  // browser) while the card was out of sight: when it shows again, it asks Home Assistant again.
  // That costs no Bluetooth.
  connectedCallback() {
    this._onVisibility = this._onVisibility || (() => document.visibilityState === "visible" && this._load(true));
    document.addEventListener("visibilitychange", this._onVisibility);
    this._load(true);
  }

  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this._onVisibility);
  }

  getCardSize() { return 6; }
  getGridOptions() { return { columns: 12, min_columns: 6, rows: "auto" }; }

  // ---- the thermostat ------------------------------------------------------------------------------

  _ws(command, data = {}) {
    return this._hass.callWS({ type: `${DOMAIN}/schedule/${command}`, entity_id: this._config.entity, ...data });
  }

  _load(merge = false) {
    if (!this._hass || !this._config || this._busy) return;
    if (this._loaded === this._config.entity && !merge) return;
    this._loaded = this._config.entity;
    this._run("Loading…", () => this._ws("get"), (r) => this._show(r, merge));
  }

  _refresh() {
    this._run("Reading the seven days from the thermostat…", () => this._ws("refresh"), (r) => this._show(r));
  }

  /** merge: keep the days edited here and not saved; every other day follows the thermostat's. */
  _show({ week, read_at }, merge = false) {
    const edited = (d) => JSON.stringify(this._week[d]) !== JSON.stringify(this._saved[d]);
    if (merge && week && this._week && this._saved) {
      for (const d of DAYS) if (!edited(d)) this._week[d] = clone(week[d]);
    } else {
      this._week = week && clone(week);
    }
    this._readAt = read_at;
    this._saved = week;
    if (!this._day) this._day = DAYS[(new Date().getDay() + 6) % 7];
  }

  _save() {
    // If the save fails part-way, some days may be stored already: the week is read again, so
    // "saved" stays what the thermostat holds, and the edits stay on screen to try again.
    const entity = this._config.entity;
    const save = () => this._ws("set", { week: this._week }).catch(async (err) => {
      try {
        const r = await this._ws("refresh");
        if (this._config.entity === entity) { this._saved = r.week; this._readAt = r.read_at; }
      } catch (_) { /* the error below says enough */ }
      throw err;
    });
    this._run("Saving…", save, (r) => {
      this._show(r);
      this._msg = "Saved. The thermostat follows it from its next switch point.";
    });
  }

  _run(busyText, call, done) {
    // An answer belongs to the thermostat it was asked of: if the card was pointed at another one
    // meanwhile, the answer is dropped and the new one is read.
    const entity = this._config.entity;
    this._busy = busyText;
    this._msg = null;
    this._error = null;
    this._renderAll();
    call()
      .then((r) => { if (this._config.entity === entity) done(r); })
      .catch((err) => { if (this._config.entity === entity) this._error = err.message || String(err); })
      .finally(() => {
        this._busy = null;
        this._renderAll();
        if (this._loaded !== this._config.entity) this._load();
      });
  }

  get _changed() {
    return !!this._week && JSON.stringify(this._week) !== JSON.stringify(this._saved);
  }

  // ---- editing: every change keeps the day valid ----------------------------------------------------

  _edit(fn) {
    if (this._busy) return; // what is being saved is what the thermostat will hold
    const day = this._week[this._day];
    fn(day);
    this._msg = null;
    this._renderAll();
  }

  _setUntil(i, value) {
    this._edit((day) => {
      const lo = (i ? toMin(day[i - 1].until) : 0) + STEP;
      const hi = toMin(day[i + 1].until) - STEP;
      let m = Math.round(toMin(value || "00:00") / STEP) * STEP;
      day[i].until = toHHMM(Math.max(lo, Math.min(hi, m)));
    });
  }

  _setTemp(i, value) {
    this._edit((day) => {
      const t = Math.round(Number(value) * 2) / 2;
      if (!Number.isNaN(t)) day[i].temp = Math.max(TEMP_MIN, Math.min(TEMP_MAX, t));
    });
  }

  _add() {
    // Split the longest period in two at its middle, on the 10-minute grid.
    this._edit((day) => {
      if (day.length >= MAX_PERIODS) return;
      let best = 0, bestLen = -1;
      day.forEach((p, i) => {
        const len = toMin(p.until) - (i ? toMin(day[i - 1].until) : 0);
        if (len > bestLen) { best = i; bestLen = len; }
      });
      if (bestLen < 2 * STEP) return;
      const start = best ? toMin(day[best - 1].until) : 0;
      const mid = start + Math.floor(bestLen / 2 / STEP) * STEP;
      day.splice(best, 0, { temp: day[best].temp, until: toHHMM(mid) });
    });
  }

  _remove(i) {
    // The period goes; the one before it now lasts until where this one ended.
    this._edit((day) => {
      if (day.length <= 1) return;
      if (i === day.length - 1) { day.splice(i, 1); day[i - 1].until = "24:00"; }
      else day.splice(i, 1);
    });
  }

  _copyTo(targets) {
    if (this._busy) return;
    for (const d of targets) this._week[d] = clone(this._week[this._day]);
    this._msg = `Copied to ${targets.map((d) => DAY_NAMES[d]).join(", ")}. Save to send it.`;
    this._renderAll();
  }

  // ---- drawing ---------------------------------------------------------------------------------------

  _renderAll() {
    if (!this._config) return;
    if (!this._root) {
      this._root = this.attachShadow({ mode: "open" });
      this._root.addEventListener("click", (e) => this._onClick(e));
      this._root.addEventListener("change", (e) => this._onChange(e));
      // A time box fires "change" after each of its fields; redrawing then would drop the focus
      // half-way through typing. So a time counts when the box is left, or on Enter.
      this._root.addEventListener("focusout", (e) => this._onTimeDone(e));
      this._root.addEventListener("keydown", (e) => { if (e.key === "Enter") this._onTimeDone(e); });
    }
    const state = this._hass && this._hass.states[this._config.entity];
    const name = this._config.name || (state && state.attributes.friendly_name) || this._config.entity;
    const status = this._busy || (this._changed ? "Not saved"
      : this._readAt ? `Read ${new Date(this._readAt).toLocaleString([], { dateStyle: "short", timeStyle: "short" })}` : "");
    this._root.innerHTML = `<style>${STYLE}</style><ha-card>
      <div class="head"><div class="name">${esc(name)}</div><div class="status">${esc(status)}</div>
        <button data-act="reload" ${this._busy ? "disabled" : ""} title="Connects to the thermostat over Bluetooth">Read from the thermostat</button></div>
      ${this._week ? this._weekHtml() + this._editorHtml()
        : this._busy || this._error ? "" : `<div class="msg">Not read yet. Press "Read from the thermostat" to load its week.</div>`}
      ${this._error ? `<div class="msg error">${esc(this._error)}</div>` : ""}
      ${this._msg ? `<div class="msg">${esc(this._msg)}</div>` : ""}
    </ha-card>`;
  }

  _weekHtml() {
    const rows = DAYS.map((d) => {
      let start = 0;
      const periods = this._week[d].map((p) => {
        const end = toMin(p.until);
        const left = (start / END) * 100, width = ((end - start) / END) * 100;
        const title = `${toHHMM(start)}–${p.until}: ${p.temp} °C`;
        start = end;
        return `<div class="p" style="left:${left}%;width:${width}%;background:${tempColor(p.temp)}" title="${title}">${width > 9 ? p.temp : ""}</div>`;
      }).join("");
      return `<div class="day ${d === this._day ? "sel" : ""}" data-day="${d}"><div class="label">${DAY_NAMES[d].slice(0, 3)}</div><div class="bar">${periods}</div></div>`;
    }).join("");
    return `<div class="week">${rows}</div><div class="ticks"><div></div><div><span>0</span><span>6</span><span>12</span><span>18</span><span>24</span></div></div>`;
  }

  _editorHtml() {
    const d = this._day, day = this._week[d];
    const off = this._busy ? "disabled" : "";
    const periods = day.map((p, i) => {
      const from = i ? day[i - 1].until : "00:00";
      const last = i === day.length - 1;
      return `<div class="period">
        <span class="from">${from} –</span>
        ${last ? `<span>24:00</span>` : `<input type="time" step="600" data-until="${i}" value="${p.until}" ${off}>`}
        <input type="number" min="${TEMP_MIN}" max="${TEMP_MAX}" step="0.5" data-temp="${i}" value="${p.temp}" aria-label="°C" ${off}>
        <button class="icon" data-remove="${i}" ${day.length <= 1 || this._busy ? "disabled" : ""} title="Remove this period">✕</button>
      </div>`;
    }).join("");
    const copy = DAYS.filter((x) => x !== d).map((x) => `<label><input type="checkbox" data-copy="${x}">${DAY_NAMES[x].slice(0, 3)}</label>`).join("");
    const busy = !!this._busy;
    return `<div class="editor">
      <h3>${DAY_NAMES[d]}</h3>
      ${periods}
      <div class="row"><button data-act="add" ${day.length >= MAX_PERIODS || busy ? "disabled" : ""}>Add a switch point</button></div>
      <div class="row copy">Copy to: ${copy} <button data-act="copy" ${busy ? "disabled" : ""}>Copy</button></div>
      <div class="actions">
        <button data-act="revert" ${!this._changed || busy ? "disabled" : ""}>Undo changes</button>
        <button class="primary" data-act="save" ${!this._changed || busy ? "disabled" : ""}>Save to the thermostat</button>
      </div>
    </div>`;
  }

  _onClick(e) {
    const t = e.target.closest("[data-act],[data-day],[data-remove]");
    if (!t) return;
    if (t.dataset.day) { if (!this._busy) { this._day = t.dataset.day; this._renderAll(); } return; }
    if (t.dataset.remove !== undefined) { this._remove(Number(t.dataset.remove)); return; }
    const act = t.dataset.act;
    if (act === "reload") {
      if (this._changed && !confirm("Drop the changes that are not saved?")) return;
      this._refresh();
    } else if (act === "add") this._add();
    else if (act === "save") this._save();
    else if (act === "revert") { this._week = clone(this._saved); this._msg = null; this._renderAll(); }
    else if (act === "copy") {
      const targets = [...this._root.querySelectorAll("[data-copy]:checked")].map((x) => x.dataset.copy);
      if (targets.length) this._copyTo(targets);
    }
  }

  _onTimeDone(e) {
    const t = e.target;
    if (t.dataset && t.dataset.until !== undefined && t.value && t.value !== this._week[this._day][Number(t.dataset.until)].until)
      this._setUntil(Number(t.dataset.until), t.value);
  }

  _onChange(e) {
    const t = e.target;
    if (t.dataset.temp !== undefined) this._setTemp(Number(t.dataset.temp), t.value);
  }
}

customElements.define("eq3-schedule-card", Eq3ScheduleCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "eq3-schedule-card",
  name: "eQ-3 thermostat schedule",
  description: "The weekly schedule of an eQ-3 thermostat, to see and to edit.",
  preview: false,
});
