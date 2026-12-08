// Pure CSV parsing and local checks. The API validates the complete snapshot.
// Money stays as text; this module never converts an amount to Number.

export const schemas = Object.freeze({
  invoices: Object.freeze(["invoice_id", "invoice_reference", "customer_id", "currency", "amount", "issued_on", "due_on"]),
  payments: Object.freeze(["payment_id", "invoice_reference", "customer_id", "currency", "amount", "paid_on", "status"]),
  refunds: Object.freeze(["refund_id", "payment_id", "currency", "amount", "refunded_on", "status"]),
});

export const limits = Object.freeze({ maxFileBytes: 10 * 1024 * 1024, maxRecords: 10000, maxCellCharacters: 1024 });
const precision = Object.freeze({ INR: 2, USD: 2, EUR: 2, GBP: 2, JPY: 0, KWD: 3 });
const maxColumns = Math.max(...Object.values(schemas).map((fields) => fields.length));
const edgeWhitespace = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/gu;

export class CSVImportError extends Error {
  constructor(code, message, row = null, column = null) {
    super(`${row === null ? "" : `Row ${row}: `}${message}`);
    this.name = "CSVImportError";
    this.code = code;
    this.row = row;
    this.column = column;
  }
}

function fail(code, message, row = null, column = null) {
  throw new CSVImportError(code, message, row, column);
}

function readRows(text) {
  const rows = [];
  let cells = [], cell = "", state = "start", line = 1, startLine = 1;
  const append = (character) => {
    cell += character;
    if (cell.length > limits.maxCellCharacters) fail("CELL_TOO_LONG", "A cell exceeds the import length limit.", startLine);
  };
  const finishCell = () => {
    cells.push(cell);
    if (cells.length > maxColumns) fail("TOO_MANY_COLUMNS", "The CSV has too many columns.", startLine);
    cell = "";
    state = "start";
  };
  const finishRow = () => {
    finishCell();
    if (!(cells.length === 1 && cells[0].replace(edgeWhitespace, "") === "")) {
      rows.push({ cells, line: startLine });
      if (rows.length > limits.maxRecords + 1) fail("TOO_MANY_RECORDS", `Import at most ${limits.maxRecords} records per file.`, startLine);
    }
    cells = [];
  };
  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];
    if (state === "quoted") {
      if (character === '"') {
        if (text[index + 1] === '"') { append('"'); index += 1; }
        else state = "after_quote";
      } else {
        append(character);
        if (character === "\r") {
          if (text[index + 1] === "\n") { append("\n"); index += 1; }
          line += 1;
        } else if (character === "\n") line += 1;
      }
      continue;
    }
    if (character === ",") { finishCell(); continue; }
    if (character === "\r" || character === "\n") {
      finishRow();
      if (character === "\r" && text[index + 1] === "\n") index += 1;
      line += 1;
      startLine = line;
      continue;
    }
    if (state === "after_quote") fail("MALFORMED_CSV", "Only a comma or line ending may follow a closing quote.", startLine);
    if (character === '"') {
      if (state !== "start") fail("MALFORMED_CSV", "Quote a complete cell and escape inner quotes by doubling them.", startLine);
      state = "quoted";
    } else { append(character); state = "unquoted"; }
  }
  if (state === "quoted") fail("MALFORMED_CSV", "A quoted cell is not closed.", startLine);
  if (state !== "start" || cell !== "" || cells.length > 0) finishRow();
  return rows;
}

function identifier(raw, field, line, optional = false) {
  const value = raw.replace(edgeWhitespace, "");
  if (optional && value === "") return null;
  if (!value || [...value].length > 128 || /[\p{C}\p{Z}]/u.test(value.replaceAll(" ", ""))) {
    fail("INVALID_TEXT", `${field} must contain 1–128 printable characters.`, line, field);
  }
  return value;
}

function dateCell(value, field, line) {
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value)) fail("INVALID_DATE", `${field} must use YYYY-MM-DD.`, line, field);
  const [year, month, day] = value.split("-").map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > days[month - 1]) {
    fail("INVALID_DATE", `${field} is not a calendar date.`, line, field);
  }
  return value;
}

function moneyCell(value, currency, line) {
  if (!/^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,3})?$/.test(value) || /^0(?:\.0+)?$/.test(value)) {
    fail("INVALID_AMOUNT", "amount must be a positive decimal string with at most 12 integer digits.", line, "amount");
  }
  const decimals = value.includes(".") ? value.length - value.indexOf(".") - 1 : 0;
  if (decimals > precision[currency]) fail("INVALID_AMOUNT", "amount has too many decimal places for its currency.", line, "amount");
  return value;
}

/**
 * Parse one invoice/payment/refund CSV into records for the API snapshot.
 * Header order may vary. Payment invoice_reference is the only optional column;
 * a missing/blank payment reference becomes null and remains reviewable.
 * Header-only CSV yields []; quoted multiline cells parse but text rules still
 * reject nonprintable identifiers. Cross-record and as-of checks belong to API.
 */
export function parseDataset(text, kind) {
  if (!Object.hasOwn(schemas, kind)) fail("UNKNOWN_DATASET", "Choose invoices, payments or refunds.");
  if (typeof text !== "string") fail("INVALID_FILE", "CSV input must be text.");
  if (new TextEncoder().encode(text).length > limits.maxFileBytes) fail("FILE_TOO_LARGE", "CSV exceeds the 10 MiB file limit.");
  if (text.startsWith("\uFEFF")) text = text.slice(1);
  const rows = readRows(text);
  if (rows.length === 0) fail("MISSING_HEADER", "CSV needs its column header row.");
  const headers = rows[0].cells;
  if (new Set(headers).size !== headers.length) fail("DUPLICATE_HEADER", "CSV contains a duplicate column header.", rows[0].line);
  if (headers.some((header) => !schemas[kind].includes(header))) fail("UNKNOWN_HEADER", "CSV contains an unsupported column header.", rows[0].line);
  const required = schemas[kind].filter((field) => !(kind === "payments" && field === "invoice_reference"));
  if (required.some((field) => !headers.includes(field))) fail("MISSING_HEADER", "CSV is missing one or more required column headers.", rows[0].line);
  return rows.slice(1).map(({ cells, line }) => {
    if (cells.length !== headers.length) fail("ROW_WIDTH", "The number of cells does not match the header row.", line);
    const record = {};
    for (let index = 0; index < headers.length; index += 1) record[headers[index]] = cells[index];
    record.currency = identifier(record.currency, "currency", line);
    if (!Object.hasOwn(precision, record.currency)) fail("INVALID_CURRENCY", "currency must be INR, USD, EUR, GBP, JPY or KWD.", line, "currency");
    record.amount = moneyCell(record.amount, record.currency, line);
    for (const field of schemas[kind]) {
      if (field === "amount" || field === "currency") continue;
      if (field.endsWith("_on")) record[field] = dateCell(record[field], field, line);
      else if (field === "status") {
        if (record.status !== "SETTLED") fail("INVALID_STATUS", "status must be exactly SETTLED.", line, field);
      } else if (kind === "payments" && field === "invoice_reference") {
        record[field] = identifier(record[field] ?? "", field, line, true);
      } else record[field] = identifier(record[field], field, line);
    }
    if (kind === "invoices" && record.due_on < record.issued_on) fail("INVALID_DATE", "due_on cannot precede issued_on.", line, "due_on");
    return record;
  });
}
