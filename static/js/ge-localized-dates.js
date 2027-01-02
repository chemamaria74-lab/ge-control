/* Month controls in Spanish, retaining the original ISO month input for forms and listeners. */
(() => {
  "use strict";
  const months = ["Enero","Febrero","Marzo","Abril","Mayo","Junio","Julio","Agosto","Septiembre","Octubre","Noviembre","Diciembre"];
  const controls = new WeakMap();
  const valueDescriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
  const dateSelector = 'input[type="month"],input[type="date"],input[type="datetime-local"],input[type="week"],input[type="time"]';
  const pad = n => String(n).padStart(2, "0");
  const parse = value => /^(\d{4,})-(0[1-9]|1[0-2])$/.exec(value || "");
  const currentPeriod = () => {
    const parts = new Intl.DateTimeFormat("es-MX", {timeZone:"America/Mexico_City",year:"numeric",month:"2-digit"}).formatToParts(new Date());
    return [parts.find(p => p.type === "year").value, parts.find(p => p.type === "month").value];
  };
  function option(value, label) {
    const item = document.createElement("option");
    item.value = value;
    item.textContent = label;
    return item;
  }
  function enhance(input) {
    if (controls.has(input)) return;
    const pair = document.createElement("span");
    pair.className = "ge-month-pair ge-localized-month";
    pair.setAttribute("role", "group");
    const label = input.getAttribute("aria-label") || (input.labels?.[0]?.textContent || "").trim() || "Periodo";
    pair.setAttribute("aria-label", label);
    const month = document.createElement("select");
    const year = document.createElement("select");
    month.lang = year.lang = "es-MX";
    month.setAttribute("aria-label", label + ": mes");
    year.setAttribute("aria-label", label + ": año");
    for (const select of [month, year]) {
      const description = input.getAttribute("aria-describedby");
      if (description) select.setAttribute("aria-describedby", description);
    }
    month.append(option("", "Mes"));
    months.forEach((name, i) => month.append(option(pad(i + 1), name)));
    year.append(option("", "Año"));
    for (let y = 1900; y <= Math.max(2100, Number(currentPeriod()[0]) + 10); y++) year.append(option(String(y), String(y)));
    pair.append(month, year);
    input.insertAdjacentElement("afterend", pair);
    input.classList.add("ge-month-source");
    input.tabIndex = -1;
    input.setAttribute("aria-hidden", "true");
    function ensureYear(y) {
      if (y && !Array.from(year.options).some(o => o.value === y)) year.append(option(y, y));
    }
    function sync() {
      const parsed = parse(input.value);
      const y = parsed?.[1] || "";
      ensureYear(y);
      year.value = y;
      month.value = parsed?.[2] || "";
      month.disabled = year.disabled = input.disabled || input.readOnly;
      for (const select of [month, year]) select.setAttribute("aria-required", String(input.required));
      pair.hidden = input.hidden || getComputedStyle(input).display === "none" || getComputedStyle(input).visibility === "hidden";
    }
    function commit(source) {
      const [nowYear, nowMonth] = currentPeriod();
      if (!source.value) {
        input.value = "";
      } else {
        input.value = (year.value || nowYear) + "-" + (month.value || nowMonth);
      }
      sync();
      input.dispatchEvent(new Event("input", {bubbles:true}));
      input.dispatchEvent(new Event("change", {bubbles:true}));
    }
    for (const select of [month, year]) {
      select.addEventListener("input", event => event.stopPropagation());
      select.addEventListener("change", event => { event.stopPropagation(); commit(select); });
    }
    input.addEventListener("input", sync);
    input.addEventListener("change", sync);
    input.addEventListener("focus", () => month.focus());
    input.addEventListener("invalid", event => {
      event.preventDefault();
      month.focus();
      month.setCustomValidity(input.validationMessage);
      month.reportValidity();
      month.setCustomValidity("");
    });
    if (valueDescriptor?.get && valueDescriptor?.set && !Object.hasOwn(input, "value")) {
      Object.defineProperty(input, "value", {
        configurable:true,
        get() { return valueDescriptor.get.call(this); },
        set(value) { valueDescriptor.set.call(this, value); sync(); }
      });
    }
    if (input.form) input.form.addEventListener("reset", () => setTimeout(sync, 0));
    controls.set(input, sync);
    sync();
  }
  function localize(input) {
    if (input.lang !== "es-MX") input.lang = "es-MX";
    if (input.matches('input[type="month"]')) enhance(input);
  }
  function scan(root) {
    if (root.nodeType !== 1 && root.nodeType !== 9) return;
    if (root.matches?.(dateSelector)) localize(root);
    root.querySelectorAll(dateSelector).forEach(localize);
  }
  function start() {
    scan(document);
    const observer = new MutationObserver(records => {
      for (const record of records) {
        if (record.type === "childList") record.addedNodes.forEach(scan);
        else if (record.target.matches?.(dateSelector)) {
          localize(record.target);
          controls.get(record.target)?.();
        }
      }
    });
    observer.observe(document.documentElement, {subtree:true,childList:true,attributes:true,attributeFilter:["type","value","disabled","readonly","required","hidden","class","style"]});
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, {once:true});
  else start();
})();
