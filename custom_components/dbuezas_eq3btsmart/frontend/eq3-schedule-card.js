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
 * or saved. Only "Read" and "Save" use Bluetooth.
 */
const DOMAIN = "dbuezas_eq3btsmart";

// ---- which thermostat: fixed by `entity` in the card's YAML, or picked on the card -------------------
// The last one picked on a card, in this browser: a new card starts on it. Read once per card, so a
// pick on one card never moves another.
const PICKED = `${DOMAIN}.thermostat`;
const thermostats = (hass) => Object.values(hass.entities || {})
  .filter((e) => e.platform === DOMAIN && e.entity_id.startsWith("climate."))
  .map((e) => ({ id: e.entity_id, name: (hass.states[e.entity_id] || {}).attributes?.friendly_name || e.entity_id }))
  .sort((a, b) => a.name.localeCompare(b.name));
function chosenThermostat(config, hass, picked) {
  if (config.entity) return config.entity;
  const all = hass ? thermostats(hass) : [];
  return (all.find((t) => t.id === picked) || all[0] || {}).id || null;
}
const pickerHtml = (hass, current, disabled = false) => `<select class="pick" aria-label="Thermostat" ${disabled ? "disabled" : ""}>${thermostats(hass).map((t) =>
  `<option value="${t.id}" ${t.id === current ? "selected" : ""}>${t.name.replace(/[&<>"]/g, "")}</option>`).join("")}</select>`;
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_NAMES = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
const MAX_PERIODS = 7; // the thermostat stores seven (temperature, until) pairs a day
const STEP = 10; // minutes: the thermostat's time grid
const END = 1440;
const TEMP_MIN = 4.5, TEMP_MAX = 30; // 4.5 is "off" and 30 "on", as on the thermostat

const toMin = (hhmm) => { const [h, m] = hhmm.split(":").map(Number); return h * 60 + m; };
const toHHMM = (min) => `${String(Math.floor(min / 60)).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
const SAVING = "Saving…";
const clone = (x) => JSON.parse(JSON.stringify(x));
// eQ-3's factory programme, every day: 17 °C, 21 °C from 06:00 to 09:00 and from 17:00 to 23:00.
const FACTORY_DAY = [
  { temp: 17, until: "06:00" }, { temp: 21, until: "09:00" }, { temp: 17, until: "17:00" },
  { temp: 21, until: "23:00" }, { temp: 17, until: "24:00" },
];
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// 5 °C blue to 29.5 °C red, through the middle at about 18 °C.
// Cool to warm, muted, between fixed stops: a blue for setback, sand around 19 °C, terracotta warm.
const COLOR_STOPS = [[5, [66, 99, 145]], [14, [78, 128, 168]], [17, [104, 160, 150]], [19, [205, 176, 102]],
  [21, [214, 140, 82]], [24, [192, 92, 66]], [30, [160, 62, 58]]];
function tempColor(t) {
  const i = COLOR_STOPS.findIndex(([at]) => t <= at);
  if (i <= 0) return `rgb(${COLOR_STOPS[i === 0 ? 0 : COLOR_STOPS.length - 1][1]})`;
  const [[a, ca], [b, cb]] = [COLOR_STOPS[i - 1], COLOR_STOPS[i]];
  const x = (t - a) / (b - a);
  return `rgb(${ca.map((c, k) => Math.round(c + (cb[k] - c) * x))})`;
}

const STYLE = `
  ha-card { padding: 12px; }
  .head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0 4px 8px; }
  .head .name { min-width: 0; flex: 1 1 12em; }
  .head .pick { width: 100%; }
  .pick { font: inherit; font-size: 1em; padding: 4px 6px; border-radius: 6px; max-width: 100%;
    border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
  .name { flex: 1; font-size: 1.1em; color: var(--primary-text-color); }
  .status { font-size: .8em; color: var(--secondary-text-color); margin: -4px 4px 8px; }
  button.read { padding: 6px 18px; }
  .week { display: grid; gap: 6px; }
  .day { display: grid; grid-template-columns: 2.6em 1fr; align-items: center; gap: 8px; cursor: pointer;
    border-radius: 8px; padding: 2px 4px; }
  .day.sel { background: var(--secondary-background-color); }
  .day .label { font-weight: 600; color: var(--primary-text-color); }
  .bar { position: relative; height: 26px; border-radius: 6px; overflow: hidden; background: var(--divider-color); }
  .bar .p { position: absolute; top: 0; bottom: 0; display: flex; align-items: center; justify-content: center;
    font-size: .78em; color: #fff; overflow: hidden; white-space: nowrap; text-shadow: 0 0 2px rgba(0,0,0,.5);
    box-shadow: inset -2px 0 0 var(--card-background-color, #1c1c1c); } /* a gap at each switch point */
  .bar .p:last-child { box-shadow: none; }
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
  button.primary:disabled { background: var(--card-background-color); color: var(--secondary-text-color);
    border-color: var(--divider-color); opacity: 1; }
  button:disabled { opacity: .45; cursor: default; }
  button.icon { padding: 4px 0; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
  .copy label { display: inline-flex; align-items: center; gap: 3px; margin-right: 8px; font-size: .9em; }
  .actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 12px; }
  .presets { margin-top: 12px; padding-top: 8px; border-top: 1px solid var(--divider-color); }
  .presets .title { font-size: .9em; color: var(--secondary-text-color); margin-bottom: 6px; }
  .preset { display: flex; gap: 6px; margin: 4px 0; }
  .preset button:first-child { flex: 1; text-align: left; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  button.plain { border: none; background: none; padding: 4px 0; color: var(--secondary-text-color); font-size: .85em; }
  .msg { margin: 8px 4px 0; font-size: .85em; color: var(--secondary-text-color); }
  .msg.error { color: var(--error-color); }
`;

class Eq3ScheduleCard extends HTMLElement {
  constructor() {
    super();
    this._picked = localStorage.getItem(PICKED);
  }

  static getConfigForm() {
    return { schema: [
      { name: "entity", selector: { entity: { domain: "climate", integration: DOMAIN } } },
      { name: "name", selector: { text: {} } },
    ] };
  }

  static getStubConfig() {
    return {}; // no thermostat set: it is picked on the card
  }

  /** The thermostat shown: the YAML's `entity`, else the one picked on the card. */
  get _entity() {
    return this._config ? chosenThermostat(this._config, this._hass, this._picked) : null;
  }

  setConfig(config) {
    this._config = config;
    this._renderAll();
    this._load();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._loadPresets();
    if (first || this._stateFor !== this._entity) { this._load(); this._renderAll(); }
    // The picker's names come with the states, which can arrive after the card (Home Assistant
    // starting): redraw when they change, and only then, so an open list is not closed.
    else if (this._pickerFor() !== this._lastPicker) this._renderAll();
  }

  // The week may have changed elsewhere (the set_schedule action, the Fetch Schedule button, another
  // browser) while the card was out of sight: when it shows again, it asks Home Assistant again.
  // That costs no Bluetooth.
  connectedCallback() {
    this._onVisibility = this._onVisibility || (() => document.visibilityState === "visible" && this._sync());
    document.addEventListener("visibilitychange", this._onVisibility);
    this._sync();
  }

  _sync() {
    this._load(true);
    this._loadPresets();
  }

  // ---- presets: named weeks, kept in Home Assistant and shared by every thermostat. No Bluetooth. ----

  _presetCall(command, data = {}, done = null) {
    if (!this._hass) return;
    this._hass.callWS({ type: `${DOMAIN}/schedule/${command}`, ...data })
      .then((r) => { this._presets = r.presets; if (done) this._msg = done; this._renderAll(); })
      .catch((err) => { this._msg = null; this._error = err.message || String(err); this._renderAll(); });
  }

  _loadPresets() { this._presetCall("presets"); }

  _savePreset() {
    const input = this._root.querySelector("[data-preset-name]");
    const name = input.value.trim();
    if (!name || !this._week) return;
    if ((this._presets || []).some((p) => p.name === name) && !confirm(`Replace the preset "${name}"?`)) return;
    this._error = null;
    this._presetCall("preset_save", { name, week: this._week }, `Saved as the preset "${name}".`);
  }

  _usePreset(week, what) {
    if (this._busy || !this._entity) return;
    if (this._changed && !confirm("Drop the changes that are not saved?")) return;
    this._day = this._day || DAYS[(new Date().getDay() + 6) % 7];
    this._week = clone(week);
    this._msg = `${what} is on screen. Save to send it to this thermostat.`;
    this._renderAll();
  }

  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this._onVisibility);
  }

  getCardSize() { return 6; }
  getGridOptions() { return { columns: 12, min_columns: 6, rows: "auto" }; }

  // ---- the thermostat ------------------------------------------------------------------------------

  _ws(command, data = {}) {
    return this._hass.callWS({ type: `${DOMAIN}/schedule/${command}`, entity_id: this._entity, ...data });
  }

  _load(merge = false) {
    if (!this._hass || !this._config) return;
    // What is on screen belongs to one thermostat. Shown another one, however it came to be (a pick,
    // the YAML, the picked one removed), the card starts over: nothing of the last one is kept.
    if (this._stateFor !== this._entity) {
      this._stateFor = this._entity;
      this._saved = null; this._week = null; this._readAt = null; this._msg = null; this._error = null;
      merge = false;
    }
    if (!this._entity || this._busy) return; // a busy run loads this one when it ends // the run in progress loads this one when it ends
    if (this._loaded === this._entity && !merge) return;
    this._loaded = this._entity;
    this._run("Loading…", () => this._ws("get"), (r) => this._show(r, merge));
  }

  _refresh() {
    if (!this._entity) return;
    this._run("Reading the seven days from the thermostat…", () => this._ws("refresh"), (r) => this._show(r));
  }

  /** merge: keep the days edited here and not saved; every other day follows the thermostat's. */
  _show({ week, read_at }, merge = false) {
    const edited = (d) => JSON.stringify(this._week[d]) !== JSON.stringify(this._saved[d]);
    if (merge && this._week) {
      // Unsaved work stays. With nothing saved to compare (a preset put on a thermostat never
      // read), all of it is unsaved work.
      if (week && this._saved) for (const d of DAYS) if (!edited(d)) this._week[d] = clone(week[d]);
    } else {
      this._week = week && clone(week);
    }
    this._readAt = read_at;
    this._saved = week;
    if (!this._day) this._day = DAYS[(new Date().getDay() + 6) % 7];
  }

  _save() {
    if (!this._entity) return;
    // If the save fails part-way, some days may be stored already: the week is read again, so
    // "saved" stays what the thermostat holds, and the edits stay on screen to try again.
    const entity = this._entity;
    const save = () => this._ws("set", { week: this._week }).catch(async (err) => {
      try {
        const r = await this._ws("refresh");
        if (this._entity === entity) { this._saved = r.week; this._readAt = r.read_at; }
      } catch (_) { /* the error below says enough */ }
      throw err;
    });
    this._run(SAVING, save, (r) => {
      this._show(r);
      this._msg = "Saved. The thermostat follows it from its next switch point.";
    });
  }

  _run(busyText, call, done) {
    // An answer belongs to the thermostat it was asked of: if the card was pointed at another one
    // meanwhile, the answer is dropped and the new one is read.
    const entity = this._entity;
    this._busy = busyText;
    this._msg = null;
    this._error = null;
    this._renderAll();
    call()
      .then((r) => { if (this._entity === entity) done(r); })
      .catch((err) => { if (this._entity === entity) this._error = err.message || String(err); })
      .finally(() => {
        this._busy = null;
        this._renderAll();
        if (this._loaded !== this._entity) this._load();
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
    const state = this._hass && this._hass.states[this._entity];
    const name = this._config.name || (state && state.attributes.friendly_name) || this._entity || "No eQ-3 thermostat";
    // Whether the week on screen is the thermostat's is said by the Save button; this line says
    // only what is going on, or when the week was read.
    const status = this._busy
      || (this._readAt ? `Read from the thermostat ${new Date(this._readAt).toLocaleString([], { dateStyle: "short", timeStyle: "short" })}` : "");
    this._root.innerHTML = `<style>${STYLE}</style><ha-card>
      <div class="head"><div class="name">${(this._lastPicker = this._pickerFor()) || esc(name)}</div>
        <button class="read" data-act="reload" ${this._busy || !this._entity ? "disabled" : ""} title="Read the week from the thermostat, over Bluetooth">Read</button></div>
      ${status ? `<div class="status">${esc(status)}</div>` : ""}
      ${this._week ? this._weekHtml() + this._editorHtml()
        : this._busy || this._error ? "" : `<div class="msg">Not read yet. Press "Read" to load its week, or start from a preset.</div>`}
      ${this._hass ? this._presetsHtml() : ""}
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
        <button class="primary" data-act="save" ${!this._changed || busy ? "disabled" : ""}>${
          this._busy === SAVING ? SAVING : this._changed ? "Save to the thermostat" : "No changes"}</button>
      </div>
    </div>`;
  }

  _pickerFor() {
    return this._config && !this._config.entity && this._hass ? pickerHtml(this._hass, this._entity, !!this._busy) : null;
  }

  _presetsHtml() {
    const busy = !!this._busy;
    return `
      <div class="presets">
        <div class="title">Presets: whole weeks, shared by all thermostats</div>
        ${(this._presets || []).map((p, i) => `<div class="preset">
          <button data-preset="${i}" ${busy || !this._entity ? "disabled" : ""} title="Put this week on screen">${esc(p.name)}</button>
          <button class="icon" data-preset-del="${i}" title="Delete this preset">✕</button></div>`).join("")}
        <div class="row"><input data-preset-name placeholder="Name this week" maxlength="60">
          <button data-act="preset-save" ${this._week && !busy ? "" : "disabled"}>Save as preset</button></div>
        <button class="plain" data-act="factory" ${busy || !this._entity ? "disabled" : ""}>Start from the factory programme</button>
      </div>`;
  }

  _onClick(e) {
    const t = e.target.closest("[data-act],[data-day],[data-remove],[data-preset],[data-preset-del]");
    if (!t) return;
    if (t.dataset.day) { if (!this._busy) { this._day = t.dataset.day; this._renderAll(); } return; }
    if (t.dataset.remove !== undefined) { this._remove(Number(t.dataset.remove)); return; }
    if (t.dataset.preset !== undefined) {
      const p = this._presets[Number(t.dataset.preset)];
      this._usePreset(p.week, `The preset "${p.name}"`);
      return;
    }
    if (t.dataset.presetDel !== undefined) {
      const p = this._presets[Number(t.dataset.presetDel)];
      if (confirm(`Delete the preset "${p.name}"?`)) this._presetCall("preset_delete", { name: p.name });
      return;
    }
    const act = t.dataset.act;
    if (act === "preset-save") this._savePreset();
    else if (act === "factory") this._usePreset(Object.fromEntries(DAYS.map((d) => [d, FACTORY_DAY])), "The factory programme");
    else if (act === "reload") {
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

  _pick(entity) {
    if (this._busy) { this._renderAll(); return; } // a read or a save belongs to the one shown
    if (entity === this._entity) return;
    if (this._changed && !confirm("Drop the changes that are not saved?")) { this._renderAll(); return; }
    this._picked = entity;
    localStorage.setItem(PICKED, entity);
    this._load();
    this._renderAll();
  }

  _onChange(e) {
    const t = e.target;
    if (t.classList.contains("pick")) { this._pick(t.value); return; }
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
