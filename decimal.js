// Decimal input shared by the forms: comma or dot, never a silent truncation.
// Returns NaN for anything else, including thousands separators ("1.234,56").
// The decimals limit also rejects "1.000" where it could mean one thousand.
function parseDecimal(value, maxDecimals = 2) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : NaN;
  const m = /^(\d*)(?:[.,](\d*))?$/.exec(String(value ?? '').trim());
  if (!m || !(m[1] || m[2]) || (m[2] || '').length > maxDecimals) return NaN;
  return Number(`${m[1] || 0}.${m[2] || 0}`);
}

if (typeof module !== 'undefined') module.exports = { parseDecimal };
