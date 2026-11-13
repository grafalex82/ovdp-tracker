"use strict";

const tableSortCollator = new Intl.Collator("ru", { sensitivity: "base" });
const tableSortColumns = {
  portfolio: ["isin", "quantity", "coupon", "coupon-date", "remaining-coupons", "maturity-date", "nominal-rate", "xirr",
    "share"],
  "upcoming-payments": ["isin", "purchase", "bank", "kind", "planned-date", "planned-amount", "status"],
};


// Read a validated preference, retaining known columns even when the current view cannot display them.
function readTableSortPreference(tableName) {
  try {
    const columns = tableSortColumns[tableName];
    if (!Array.isArray(columns)) return null;
    const preference = JSON.parse(localStorage.getItem(`ovdp-tracker:table-sort:v1:${tableName}`));
    if (!preference || typeof preference !== "object" || Object.keys(preference).length !== 2) return null;
    if (!columns.includes(preference.column) || !["asc", "desc"].includes(preference.direction)) return null;
    return { column: preference.column, direction: preference.direction };
  } catch {
    // Blocked storage or malformed JSON must leave the table usable in its configured default order.
    return null;
  }
}


// Persist an explicit heading choice without letting unavailable or full storage interrupt sorting.
function writeTableSortPreference(tableName, column, direction) {
  try {
    localStorage.setItem(`ovdp-tracker:table-sort:v1:${tableName}`, JSON.stringify({ column, direction }));
  } catch {
    // Keep the in-page choice active when the browser refuses to save it.
  }
}


// Normalize exact decimal keys, including exponent notation, without converting their digits to Number.
function parseTableSortDecimal(value) {
  // Separate the sign, significant digits and decimal exponent from the server's numeric key.
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(value);
  if (!match || !(match[2] || match[3])) return null;
  const fraction = match[3] || "";
  const digits = (match[2] + fraction).replace(/^0+/, "") || "0";

  // Represent zero separately and compare decimal magnitudes without expanding large exponents.
  return {
    sign: digits === "0" ? 0 : match[1] === "-" ? -1 : 1,
    digits,
    magnitude: BigInt(digits.length) + BigInt(match[4] || "0") - BigInt(fraction.length),
  };
}


// Compare normalized decimal coefficients exactly, keeping equivalent numeric spellings equal.
function compareTableSortDecimals(left, right) {
  // Resolve signs and magnitudes before aligning the remaining significant digits.
  if (left.sign !== right.sign) return left.sign < right.sign ? -1 : 1;
  if (left.sign === 0) return 0;
  if (left.magnitude !== right.magnitude) return (left.magnitude < right.magnitude ? -1 : 1) * left.sign;

  // Pad coefficients only to the longer input, preserving precision without allocating exponent-sized strings.
  const length = Math.max(left.digits.length, right.digits.length);
  const a = left.digits.padEnd(length, "0");
  const b = right.digits.padEnd(length, "0");
  return (a < b ? -1 : a > b ? 1 : 0) * left.sign;
}


// Read typed source values while distinguishing missing keys from numeric zero.
function readTableSortValue(cell, type) {
  // Keep missing or empty keys out of the comparison without consulting localized cell text.
  const value = cell?.getAttribute("data-sort-value");
  if (value === null || value === undefined || value === "") return null;

  // Preserve exact decimals and recover the original finite XIRR float without display rounding.
  if (type === "integer" || type === "decimal") return parseTableSortDecimal(value);
  if (type === "float") {
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }
  return value;
}


// Compare defined keys using exact numbers, Russian names, or lexical ISO dates and identifiers.
function compareTableSortValues(left, right, type) {
  if (type === "integer" || type === "decimal") return compareTableSortDecimals(left, right);
  if (type === "text") return tableSortCollator.compare(left, right);
  return left < right ? -1 : left > right ? 1 : 0;
}


// Capture a table's original data rows and return a function that reorders those same DOM elements.
function createTableSorter(table) {
  // Index only explicitly sortable columns and exclude explanatory rows spanning multiple columns.
  const body = table.tBodies[0];
  const columns = new Map(Array.from(table.querySelectorAll("thead th[data-sort-column]"), header => [
    header.dataset.sortColumn, { index: header.cellIndex, type: header.dataset.sortType },
  ]));
  const rows = Array.from(body?.rows || []).filter(row => !row.querySelector("[colspan]"));
  const originalRows = rows.map((element, index) => ({
    element, index,
    values: new Map(Array.from(columns, ([name, column]) => [
      name, readTableSortValue(element.cells[column.index], column.type),
    ])),
  }));

  // Sort one column while keeping missing values last and ties in their original server order.
  function sortRows(columnName, direction = "asc") {
    // Ignore unavailable columns or directions without moving data or an empty-state explanation.
    const column = columns.get(columnName);
    if (!column || !["asc", "desc"].includes(direction) || !originalRows.length) return;
    const multiplier = direction === "desc" ? -1 : 1;

    // Apply direction only to defined, unequal keys so nulls and ties have direction-independent placement.
    const ordered = originalRows.slice().sort((left, right) => {
      const a = left.values.get(columnName);
      const b = right.values.get(columnName);
      if (a === null && b !== null) return 1;
      if (a !== null && b === null) return -1;
      const compared = a === null ? 0 : compareTableSortValues(a, b, column.type);
      return compared * multiplier || left.index - right.index;
    });

    // Move existing rows to retain their links, event listeners, identities and displayed financial values.
    for (const row of ordered) body.append(row.element);
  }

  // Keep the captured original order available for every subsequent column or direction choice.
  return sortRows;
}


// Enhance one server-rendered table with native heading buttons and a single active sort indicator.
function initializeSortableTable(table) {
  // Capture the server order once and keep the table's configured defaults for unavailable preferences.
  const sortRows = createTableSorter(table);
  const headers = Array.from(table.querySelectorAll("thead th[data-sort-column]"));
  let activeColumn = table.dataset.sortDefaultColumn;
  let activeDirection = table.dataset.sortDefaultDirection;

  // Reorder only the body and update existing headings so the active button retains keyboard focus.
  function applySort(column, direction) {
    // Keep the selected column and direction in step with the displayed row order.
    sortRows(column, direction);
    activeColumn = column;
    activeDirection = direction;

    // Expose direction on just the active header and hide decorative arrows from assistive technology.
    for (const header of headers) {
      const selected = header.dataset.sortColumn === column;
      const indicator = header.querySelector(".table-sort-indicator");
      if (selected) header.setAttribute("aria-sort", direction === "asc" ? "ascending" : "descending");
      else header.removeAttribute("aria-sort");
      indicator.textContent = selected ? direction === "asc" ? "↑" : "↓" : "";
    }
  }


  // Restore only a currently available column without rewriting a valid preference for another view.
  function restoreSort() {
    const preference = readTableSortPreference(table.dataset.sortTable);
    const applicable = preference && headers.some(header => header.dataset.sortColumn === preference.column);
    applySort(
      applicable ? preference.column : table.dataset.sortDefaultColumn,
      applicable ? preference.direction : table.dataset.sortDefaultDirection,
    );
  }

  // Add controls only when JavaScript runs, preserving the original label and native Enter/Space activation.
  for (const header of headers) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "table-sort-button";
    const label = document.createElement("span");
    label.className = "table-sort-label";
    label.append(...header.childNodes);
    const indicator = document.createElement("span");
    indicator.className = "table-sort-indicator";
    indicator.setAttribute("aria-hidden", "true");
    button.append(label, indicator);
    button.addEventListener("click", () => {
      const column = header.dataset.sortColumn;
      const direction = column === activeColumn && activeDirection === "asc" ? "desc" : "asc";
      applySort(column, direction);
      writeTableSortPreference(table.dataset.sortTable, column, direction);
    });
    header.classList.add("table-sort-header");
    header.append(button);
  }

  // Restore preferences on entry and after Back/Forward revives an older document from the browser's cache.
  restoreSort();
  window.addEventListener("pageshow", event => {
    if (event.persisted) restoreSort();
  });
}


// Enable sorting only for the portfolio and upcoming-payment tables that explicitly opt in.
for (const table of document.querySelectorAll("table[data-sort-table]")) initializeSortableTable(table);
