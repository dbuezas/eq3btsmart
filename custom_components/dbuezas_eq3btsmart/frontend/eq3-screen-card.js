/*
 * eq3-screen-card: the screen of an eQ-3 thermostat on the 2.0x firmware, live, with its buttons.
 * Served and registered by the dbuezas_eq3btsmart integration: nothing to install.
 *
 *   type: custom:eq3-screen-card
 *   entity: climate.living_thermostat
 *
 * The integration holds the thermostat's screen lease while a card watches (websocket
 * dbuezas_eq3btsmart/screen/subscribe) and sends the 13 segment bytes on every change. This card
 * draws them. It watches only while it is on the page and the browser tab is visible.
 *
 * The drawing and the segment tables come from the 2.0x firmware's web app (eq3-custom-fw:
 * webapp/src/components/PanelArt.tsx, and webapp/src/device/lcd_tables.ts, which is generated from
 * the firmware image). Bit n is bit (n & 7) of byte (n >> 3).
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

// lcd_tables.ts: [slot][segment a..g] -> bit. Slot 0 is the rightmost digit.
const SEGMAP = [[1, 29, 57, 85, 58, 2, 30], [3, 31, 59, 87, 60, 4, 32], [5, 33, 61, 89, 62, 6, 34], [7, 35, 63, 91, 65, 9, 37]];
const SYM_A = [66, 67, 11, 0, 102, 39, 56, 88, 86, 90, 94, 95, 28, 84]; // the 14 fixed icons
const SYM_B = [96, 68, 40, 12, 13, 41, 69, 97, 98, 70, 42, 14, 15, 43, 71, 99, 100, 72, 44, 16, 17, 45, 73, 101];
const DAYS = [38, 10, 93, 92, 64, 36, 8]; // Monday first
// Which drawn element each icon is. Index 4 is a table entry for a segment this glass does not have.
const ICON = { 0: "suitcase", 1: "moon", 2: "sun", 3: "degree", 5: "window", 6: "battery", 7: "dp-after-2",
  8: "dp-after-3", 9: "colon", 10: "Manu", 11: "Auto", 12: "pct", 13: "hour-ticks" };

// cmd 0x19 codes (PROTOCOL.md 5.8).
const BOOST = 1, MODE = 2, COMFORT = 3, WHEEL_RIGHT = 4, WHEEL_LEFT = 5, LOCK_GRIP = 0x86;
const LONG_MS = 500; // held this long, a press is sent as a long one
const LONG_HOLD = 4; // half-seconds: 2 s, past the thermostat's long-press threshold

function litSegments(bytes) {
  const lit = (bit) => (bytes[bit >> 3] >> (bit & 7)) & 1;
  const on = new Set();
  SYM_B.forEach((bit, i) => lit(bit) && on.add(`bar${i}`));
  DAYS.forEach((bit, i) => lit(bit) && on.add(`day${i}`));
  SYM_A.forEach((bit, i) => ICON[i] && lit(bit) && on.add(ICON[i]));
  SEGMAP.forEach((slot, i) => slot.forEach((bit, k) => lit(bit) && on.add(`d${i}.${"abcdefg"[k]}`)));
  return on;
}

// PanelArt.tsx, as plain SVG. One element per real segment, traced off a photo of the device.
const PANEL_SVG = `<svg viewBox="0 0 1000 580" class="lcd">
<rect x="0" y="0" width="1000" height="580" rx="16" class="glass" />
<rect x="65.0" y="46" width="31.1" height="36" class="seg" data-seg="bar0" />
<rect x="102.1" y="46" width="31.1" height="36" class="seg" data-seg="bar1" />
<rect x="139.2" y="46" width="31.1" height="36" class="seg" data-seg="bar2" />
<rect x="176.4" y="46" width="31.1" height="36" class="seg" data-seg="bar3" />
<rect x="213.5" y="46" width="31.1" height="36" class="seg" data-seg="bar4" />
<rect x="250.6" y="46" width="31.1" height="36" class="seg" data-seg="bar5" />
<rect x="287.8" y="46" width="31.1" height="36" class="seg" data-seg="bar6" />
<rect x="324.9" y="46" width="31.1" height="36" class="seg" data-seg="bar7" />
<rect x="362.0" y="46" width="31.1" height="36" class="seg" data-seg="bar8" />
<rect x="399.1" y="46" width="31.1" height="36" class="seg" data-seg="bar9" />
<rect x="436.2" y="46" width="31.1" height="36" class="seg" data-seg="bar10" />
<rect x="473.4" y="46" width="31.1" height="36" class="seg" data-seg="bar11" />
<rect x="510.5" y="46" width="31.1" height="36" class="seg" data-seg="bar12" />
<rect x="547.6" y="46" width="31.1" height="36" class="seg" data-seg="bar13" />
<rect x="584.8" y="46" width="31.1" height="36" class="seg" data-seg="bar14" />
<rect x="621.9" y="46" width="31.1" height="36" class="seg" data-seg="bar15" />
<rect x="659.0" y="46" width="31.1" height="36" class="seg" data-seg="bar16" />
<rect x="696.1" y="46" width="31.1" height="36" class="seg" data-seg="bar17" />
<rect x="733.2" y="46" width="31.1" height="36" class="seg" data-seg="bar18" />
<rect x="770.4" y="46" width="31.1" height="36" class="seg" data-seg="bar19" />
<rect x="807.5" y="46" width="31.1" height="36" class="seg" data-seg="bar20" />
<rect x="844.6" y="46" width="31.1" height="36" class="seg" data-seg="bar21" />
<rect x="881.8" y="46" width="31.1" height="36" class="seg" data-seg="bar22" />
<rect x="918.9" y="46" width="31.1" height="36" class="seg" data-seg="bar23" />
<g class="seg lbl" data-seg="hour-ticks">
<text x="65" y="118" font-size="30" text-anchor="middle">0</text>
<text x="286" y="118" font-size="30" text-anchor="middle">6</text>
<text x="508" y="118" font-size="30" text-anchor="middle">12</text>
<text x="729" y="118" font-size="30" text-anchor="middle">18</text>
<text x="950" y="118" font-size="30" text-anchor="middle">24</text>
</g>
<polygon points="223.16,156 232.16,147.0 303.84000000000003,147.0 312.84000000000003,156 303.84000000000003,165.0 232.16,165.0" class="seg" data-seg="d3.a" />
<polygon points="324,167.16 333.0,176.16 333.0,282.91999999999996 324,291.91999999999996 315.0,282.91999999999996 315.0,176.16" class="seg" data-seg="d3.b" />
<polygon points="324,303.08 333.0,312.08 333.0,418.84 324,427.84 315.0,418.84 315.0,312.08" class="seg" data-seg="d3.c" />
<polygon points="223.16,439 232.16,430.0 303.84000000000003,430.0 312.84000000000003,439 303.84000000000003,448.0 232.16,448.0" class="seg" data-seg="d3.d" />
<polygon points="212,303.08 221.0,312.08 221.0,418.84 212,427.84 203.0,418.84 203.0,312.08" class="seg" data-seg="d3.e" />
<polygon points="212,167.16 221.0,176.16 221.0,282.91999999999996 212,291.91999999999996 203.0,282.91999999999996 203.0,176.16" class="seg" data-seg="d3.f" />
<polygon points="223.16,297.5 232.16,288.5 303.84000000000003,288.5 312.84000000000003,297.5 303.84000000000003,306.5 232.16,306.5" class="seg" data-seg="d3.g" />
<polygon points="393.16,156 402.16,147.0 473.84000000000003,147.0 482.84000000000003,156 473.84000000000003,165.0 402.16,165.0" class="seg" data-seg="d2.a" />
<polygon points="494,167.16 503.0,176.16 503.0,282.91999999999996 494,291.91999999999996 485.0,282.91999999999996 485.0,176.16" class="seg" data-seg="d2.b" />
<polygon points="494,303.08 503.0,312.08 503.0,418.84 494,427.84 485.0,418.84 485.0,312.08" class="seg" data-seg="d2.c" />
<polygon points="393.16,439 402.16,430.0 473.84000000000003,430.0 482.84000000000003,439 473.84000000000003,448.0 402.16,448.0" class="seg" data-seg="d2.d" />
<polygon points="382,303.08 391.0,312.08 391.0,418.84 382,427.84 373.0,418.84 373.0,312.08" class="seg" data-seg="d2.e" />
<polygon points="382,167.16 391.0,176.16 391.0,282.91999999999996 382,291.91999999999996 373.0,282.91999999999996 373.0,176.16" class="seg" data-seg="d2.f" />
<polygon points="393.16,297.5 402.16,288.5 473.84000000000003,288.5 482.84000000000003,297.5 473.84000000000003,306.5 402.16,306.5" class="seg" data-seg="d2.g" />
<polygon points="563.16,156 572.16,147.0 643.8399999999999,147.0 652.8399999999999,156 643.8399999999999,165.0 572.16,165.0" class="seg" data-seg="d1.a" />
<polygon points="664,167.16 673.0,176.16 673.0,282.91999999999996 664,291.91999999999996 655.0,282.91999999999996 655.0,176.16" class="seg" data-seg="d1.b" />
<polygon points="664,303.08 673.0,312.08 673.0,418.84 664,427.84 655.0,418.84 655.0,312.08" class="seg" data-seg="d1.c" />
<polygon points="563.16,439 572.16,430.0 643.8399999999999,430.0 652.8399999999999,439 643.8399999999999,448.0 572.16,448.0" class="seg" data-seg="d1.d" />
<polygon points="552,303.08 561.0,312.08 561.0,418.84 552,427.84 543.0,418.84 543.0,312.08" class="seg" data-seg="d1.e" />
<polygon points="552,167.16 561.0,176.16 561.0,282.91999999999996 552,291.91999999999996 543.0,282.91999999999996 543.0,176.16" class="seg" data-seg="d1.f" />
<polygon points="563.16,297.5 572.16,288.5 643.8399999999999,288.5 652.8399999999999,297.5 643.8399999999999,306.5 572.16,306.5" class="seg" data-seg="d1.g" />
<polygon points="733.16,156 742.16,147.0 813.8399999999999,147.0 822.8399999999999,156 813.8399999999999,165.0 742.16,165.0" class="seg" data-seg="d0.a" />
<polygon points="834,167.16 843.0,176.16 843.0,282.91999999999996 834,291.91999999999996 825.0,282.91999999999996 825.0,176.16" class="seg" data-seg="d0.b" />
<polygon points="834,303.08 843.0,312.08 843.0,418.84 834,427.84 825.0,418.84 825.0,312.08" class="seg" data-seg="d0.c" />
<polygon points="733.16,439 742.16,430.0 813.8399999999999,430.0 822.8399999999999,439 813.8399999999999,448.0 742.16,448.0" class="seg" data-seg="d0.d" />
<polygon points="722,303.08 731.0,312.08 731.0,418.84 722,427.84 713.0,418.84 713.0,312.08" class="seg" data-seg="d0.e" />
<polygon points="722,167.16 731.0,176.16 731.0,282.91999999999996 722,291.91999999999996 713.0,282.91999999999996 713.0,176.16" class="seg" data-seg="d0.f" />
<polygon points="733.16,297.5 742.16,288.5 813.8399999999999,288.5 822.8399999999999,297.5 813.8399999999999,306.5 742.16,306.5" class="seg" data-seg="d0.g" />
<g class="seg" data-seg="colon">
<circle cx="522" cy="257" r="9" />
<circle cx="522" cy="345" r="9" />
</g>
<circle cx="514" cy="431" r="9" class="seg" data-seg="dp-after-2" />
<circle cx="685" cy="431" r="9" class="seg" data-seg="dp-after-3" />
<text x="236" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day0">Mo</text>
<text x="318" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day1">Tu</text>
<text x="400" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day2">We</text>
<text x="482" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day3">Th</text>
<text x="564" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day4">Fr</text>
<text x="646" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day5">Sa</text>
<text x="728" y="512" font-size="34" text-anchor="middle" class="seg lbl" data-seg="day6">Su</text>
<g style="fill:none" class="seg" data-seg="sun">
<circle cx="92" cy="198" r="13" stroke-width="6" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(0 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(45 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(90 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(135 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(180 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(225 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(270 92 198)" />
<line x1="92" y1="178" x2="92" y2="170" stroke-width="6" stroke-linecap="round" transform="rotate(315 92 198)" />
</g>
<path d="M 97 281 A 20 20 0 1 0 97 319 A 15 15 0 1 1 97 281 Z" class="seg" data-seg="moon" />
<g style="fill:none" stroke-width="5" class="seg" data-seg="window">
<rect x="139" y="262" width="47" height="50" />
<path d="M 152 278 L 186 269 L 186 313 L 152 324 Z" />
</g>
<text x="128" y="382" font-size="30" text-anchor="middle" class="seg lbl" data-seg="Auto">Auto</text>
<text x="128" y="420" font-size="30" text-anchor="middle" class="seg lbl" data-seg="Manu">Manu</text>
<circle style="fill:none" cx="922" cy="172" r="12" stroke-width="6" class="seg" data-seg="degree" />
<text x="918" y="418" font-size="42" text-anchor="middle" class="seg lbl" data-seg="pct">%</text>
<g style="fill:none" stroke-width="5" class="seg" data-seg="suitcase">
<rect x="70" y="496" width="40" height="28" />
<path d="M 82 496 L 82 488 L 98 488 L 98 496" />
</g>
<g class="seg" data-seg="battery">
<rect style="fill:none" x="876" y="495" width="48" height="26" stroke-width="5" />
<rect x="924" y="502" width="7" height="12" />
<rect x="882" y="501" width="16" height="14" />
</g>
</svg>
`;

const STYLE = `
  ha-card { padding: 12px; }
  .name { font-size: 1.1em; margin: 0 0 8px 4px; color: var(--primary-text-color); }
  .glass-wrap { position: relative; }
  svg { display: block; width: 100%; height: auto; transition: opacity .3s; }
  .dim svg { opacity: .5; }
  .glass { fill: #a8b89a; }
  .seg { fill: #12160f; stroke: #12160f; opacity: .07; }
  .seg.lbl { stroke: none; font-family: ui-sans-serif, Helvetica, Arial, sans-serif; font-weight: 700; }
  .seg.on { opacity: 1; }
  .overlay { position: absolute; inset: 0; display: none; align-items: center; justify-content: center;
    text-align: center; padding: 12px; border-radius: 8px; background: rgba(0,0,0,.45); color: #fff;
    cursor: pointer; font-size: 1.05em; }
  .overlay.show { display: flex; }
  .rows { margin-top: 10px; display: grid; gap: 8px; }
  .row { display: flex; gap: 8px; }
  button { position: relative; flex: 1; height: 48px; overflow: hidden; border-radius: 10px;
    border: 1px solid var(--divider-color); background: var(--card-background-color);
    color: var(--primary-text-color); font: inherit; font-weight: 600; cursor: pointer;
    touch-action: none; user-select: none; -webkit-user-select: none; }
  button.turn { color: var(--info-color, #039be5); font-size: 1.7em; font-weight: 400; }
  button .fill { position: absolute; inset: 0 auto 0 0; width: 0; background: var(--primary-color); opacity: .25; }
  button.holding .fill { width: 100%; transition: width ${LONG_MS}ms linear; }
  button span { position: relative; }
  .bar { display: flex; align-items: center; gap: 8px; margin: 0 4px 8px; }
  .bar .name { flex: 1; margin: 0; min-width: 0; }
  .pick { font: inherit; font-size: 1em; padding: 4px 6px; border-radius: 6px; max-width: 100%;
    border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
  .status { font-size: .85em; color: var(--secondary-text-color); }
  .status::before { content: ""; display: inline-block; width: .6em; height: .6em; border-radius: 50%;
    margin-right: .4em; background: var(--disabled-color, #888); }
  .status.live::before { background: var(--success-color, #43a047); }
  .status.busy::before { background: var(--warning-color, #ffa600); }
  button.link { flex: 0 0 auto; height: 34px; padding: 0 14px; font-weight: 500; touch-action: auto; }
  button:disabled { opacity: .45; cursor: default; pointer-events: none; }
  .hint { margin: 6px 4px 0; font-size: .8em; color: var(--secondary-text-color); }
  .error { color: var(--error-color); margin: 8px 4px 0; }
`;

// The thermostat's layout: the wheel is the BOOST button (turn left, press, turn right), and MODE
// and COMFORT are below. A wheel detent has no long form.
const ROWS = [
  [{ what: WHEEL_LEFT, label: "↶", turn: true }, { what: BOOST, label: "BOOST", long: true }, { what: WHEEL_RIGHT, label: "↷", turn: true }],
  [{ what: MODE, label: "MODE", long: true }, { what: COMFORT, label: "COMFORT", long: true }],
];

class Eq3ScreenCard extends HTMLElement {
  constructor() {
    super();
    this._picked = localStorage.getItem(PICKED);
    this._held = new Map(); // what -> time it went down
    // Watching connects to the thermostat over Bluetooth, so it starts only when asked: opening the
    // page has no effect on the thermostat. It ends when the card leaves the page.
    this._watch = false;
    // A hidden tab ends the watch: coming back must not reconnect, or wake a pause, by itself.
    this._onVisibility = () => {
      if (document.visibilityState !== "visible" && this._watch) { this._watch = false; this._state = null; this._draw(); }
      this._reconcile();
    };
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
    this._render();
    this._reconcile();
  }

  set hass(hass) {
    const had = !!this._entity;
    this._hass = hass;
    this._updateName();
    this._reconcile();
    if (had !== !!this._entity) this._draw(); // Connect is only possible with a thermostat
  }

  getCardSize() { return 6; }
  getGridOptions() { return { columns: 6, min_columns: 4, rows: "auto" }; }

  connectedCallback() {
    clearTimeout(this._leaving);
    document.addEventListener("visibilitychange", this._onVisibility);
    this._reconcile();
  }

  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this._onVisibility);
    this._reconcile(); // stops watching while off the page
    // Home Assistant also takes a card off the page for a moment when it rearranges the columns:
    // only a card still gone a second later was left, and must be connected again by hand.
    this._leaving = setTimeout(() => {
      if (this.isConnected) return;
      this._watch = false;
      this._state = null;
      this._draw();
    }, 1000);
  }

  // ---- the subscription: watch only while on the page and visible ----------------------------------

  _wanted() {
    if (!this._watch || !this.isConnected || !this._hass || !this._config || document.visibilityState !== "visible") return null;
    return this._entity || null;
  }

  _reconcile() {
    // The thermostat shown changed by itself (the picked one was removed): its own Connect.
    if (this._watch && this._entity !== this._watching) { this._watch = false; this._state = null; this._draw(); }
    const want = this._wanted();
    const conn = this._hass && this._hass.connection;
    if (this._sub && (this._sub.key !== want || this._sub.conn !== conn)) {
      this._sub.unsubscribe();
      this._sub = null;
    }
    if (want && !this._sub && !this._retry) this._subscribe(want, conn);
    if (!want && this._retry) { clearTimeout(this._retry); this._retry = null; }
  }

  // Another thermostat: watching it needs its own Connect, as opening the card does.
  _pick(entity) {
    this._picked = entity;
    localStorage.setItem(PICKED, entity);
    this._watch = false;
    this._state = null;
    this._setError(null);
    this._reconcile();
    this._updateName();
    this._draw();
  }

  _toggleWatch() {
    if (!this._watch && !this._entity) return; // no thermostat to watch
    this._watch = !this._watch;
    this._watching = this._entity; // a watch is for this thermostat only
    if (!this._watch) this._state = null;
    this._setError(null);
    this._reconcile();
    this._draw();
  }

  _subscribe(key, conn) {
    const sub = { key, conn, unsubscribe: () => { sub.gone = true; } };
    this._sub = sub;
    conn.subscribeMessage((msg) => !sub.gone && this._onState(msg), { type: `${DOMAIN}/screen/subscribe`, entity_id: key })
      .then((unsub) => {
        if (sub.gone) unsub();
        else sub.unsubscribe = () => { sub.gone = true; unsub(); };
        this._setError(null);
      })
      .catch((err) => {
        if (sub.gone) return;
        this._sub = null;
        this._setError(err.message || err.code || String(err));
        this._retry = setTimeout(() => { this._retry = null; this._reconcile(); }, 15000);
      });
  }

  _onState(state) {
    if (state.closed) { // the integration was reloaded: end this subscription, then subscribe again
      if (this._sub) this._sub.unsubscribe();
      this._sub = null;
      this._retry = setTimeout(() => { this._retry = null; this._reconcile(); }, 2000);
      return;
    }
    this._state = state;
    this._draw();
  }

  // ---- drawing ------------------------------------------------------------------------------------

  _render() {
    if (this._root) return;
    this._root = this.attachShadow({ mode: "open" });
    this._root.innerHTML = `<style>${STYLE}</style><ha-card>
      <div class="bar"><div class="name"></div><div class="status"></div><button class="link"></button></div>
      <div class="glass-wrap dim">${PANEL_SVG}<div class="overlay"></div></div>
      <div class="rows">${ROWS.map((row) => `<div class="row">${row.map((k) =>
        `<button data-what="${k.what}" class="${k.turn ? "turn" : ""}"><div class="fill"></div><span>${k.label}</span></button>`
      ).join("")}</div>`).join("")}</div>
      <div class="hint">Tap to press. Hold a button for a long press, or MODE and COMFORT together for the child lock.</div>
      <div class="error"></div>
    </ha-card>`;
    this._segments = new Map([...this._root.querySelectorAll("[data-seg]")].map((el) => [el.dataset.seg, el]));
    this._overlay = this._root.querySelector(".overlay");
    this._overlay.addEventListener("click", () => (this._watch ? this._call("wake") : this._toggleWatch()));
    for (const button of this._root.querySelectorAll("button[data-what]")) this._bindButton(button);
    this._root.querySelector("button.link").addEventListener("click", () => this._toggleWatch());
    this._root.querySelector(".name").addEventListener("change", (e) => this._pick(e.target.value));
    this._updateName();
    this._draw();
  }

  _updateName() {
    if (!this._root || !this._config) return;
    const el = this._root.querySelector(".name");
    if (!this._config.entity && this._hass) {
      const html = pickerHtml(this._hass, this._entity);
      if (html !== this._pickerHtml) { el.innerHTML = html; this._pickerHtml = html; } // keep an open list open
      return;
    }
    this._pickerHtml = null;
    const state = this._hass && this._hass.states[this._entity];
    el.textContent = this._config.name || (state && state.attributes.friendly_name) || this._entity;
  }

  _draw() {
    if (!this._root) return;
    const state = this._state || {};
    const on = state.segments ? litSegments(state.segments.match(/../g).map((h) => parseInt(h, 16))) : new Set();
    for (const [id, el] of this._segments) el.classList.toggle("on", on.has(id));
    // Dimmed: not live yet, or the thermostat stopped answering. One look for both, as in the app.
    this._root.querySelector(".glass-wrap").classList.toggle("dim", !state.segments || !state.live || state.paused);
    this._overlay.classList.toggle("show", !this._watch || !!state.paused);
    this._overlay.textContent = !this._watch ? "Not connected. Press Connect to watch the screen."
      : state.paused ? "Paused to save the battery. Tap to watch again." : "";
    const [text, cls] = !this._watch ? ["Not connected", ""]
      : state.paused ? ["Paused", ""]
      : state.live === true ? ["Connected", "live"]
      : state.live === false ? ["Not answering", "busy"]
      : ["Connecting…", "busy"];
    const status = this._root.querySelector(".status");
    status.textContent = text;
    status.className = `status ${cls}`;
    const link = this._root.querySelector("button.link");
    link.textContent = this._watch ? "Disconnect" : "Connect";
    link.disabled = !this._entity && !this._watch;
    for (const b of this._root.querySelectorAll("button[data-what]")) b.disabled = !this._watch;
  }

  _setError(text) {
    if (this._root) this._root.querySelector(".error").textContent = text || "";
  }

  // ---- the buttons --------------------------------------------------------------------------------

  _bindButton(button) {
    const what = Number(button.dataset.what);
    const long = ROWS.flat().find((k) => k.what === what).long;
    button.addEventListener("contextmenu", (e) => e.preventDefault());
    button.addEventListener("pointerdown", (e) => {
      if (!this._watch || this._held.has(what)) return; // some browsers still deliver it to a disabled button
      e.preventDefault();
      button.setPointerCapture && button.setPointerCapture(e.pointerId);
      this._held.set(what, performance.now());
      if (long) button.classList.add("holding");
    });
    button.addEventListener("pointerup", () => this._release(what));
    button.addEventListener("pointercancel", () => { this._held.delete(what); this._clearFill(what); });
  }

  _release(what) {
    if (!this._held.has(what)) return;
    if (!this._watch) { this._held.clear(); this._clearFill(what); return; }
    const longPress = (t0) => performance.now() - t0 >= LONG_MS;
    // MODE and COMFORT held together are one gesture, the child-lock grip, as on the thermostat.
    if ((what === MODE || what === COMFORT) && this._held.has(MODE) && this._held.has(COMFORT)) {
      const hold = longPress(Math.max(this._held.get(MODE), this._held.get(COMFORT))) ? LONG_HOLD : 0;
      this._held.delete(MODE); this._held.delete(COMFORT);
      this._clearFill(MODE); this._clearFill(COMFORT);
      this._call("press", { what: LOCK_GRIP, hold });
      return;
    }
    const isLong = ROWS.flat().find((k) => k.what === what).long && longPress(this._held.get(what));
    this._held.delete(what);
    this._clearFill(what);
    this._call("press", { what, hold: isLong ? LONG_HOLD : 0 });
  }

  _clearFill(what) {
    const button = this._root.querySelector(`button[data-what="${what}"]`);
    if (button) button.classList.remove("holding");
  }

  _call(command, data = {}) {
    if (!this._hass || !this._config) return;
    this._hass.callWS({ type: `${DOMAIN}/screen/${command}`, entity_id: this._entity, ...data })
      .then(() => this._setError(null))
      .catch((err) => this._setError(err.message || String(err)));
  }
}

customElements.define("eq3-screen-card", Eq3ScreenCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "eq3-screen-card",
  name: "eQ-3 thermostat screen",
  description: "The live screen of an eQ-3 thermostat on the 2.0x firmware, with its buttons.",
  preview: false,
});
