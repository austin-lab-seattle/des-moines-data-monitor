const numericReading = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;
const summaryNumberFormat = new Intl.NumberFormat('en-US', {
  notation: 'standard', maximumFractionDigits: 2,
});
const wholeNumberFormat = new Intl.NumberFormat('en-US', {
  notation: 'standard', maximumFractionDigits: 0,
});

// Card-only display rounding. Never use this for stored readings or exports.
export const formatSummaryReadingValue = (value, instrumentId) => {
  if (value == null) return 'N/A';
  const text = String(value).trim();
  if (!numericReading.test(text) || !Number.isFinite(Number(text))) return 'N/A';
  const formatter = instrumentId === 'NO2-CAPS' || instrumentId === 'SMPS'
    ? wholeNumberFormat : summaryNumberFormat;
  const formatted = formatter.format(text);
  return formatted === '-0' ? '0' : formatted;
};

// Preserve the supplied decimal precision. Formatting must not manufacture a
// zero from a blank field or round individual observations to chart precision.
export const formatReadingValue = (value, column = '') => {
  if (value == null || String(value).trim() === '') return 'N/A';
  const text = String(value).trim();
  if (/(status|state|error)/i.test(column)) return text;
  if (!numericReading.test(text) || !Number.isFinite(Number(text))) return 'N/A';
  if (/e/i.test(text)) return text;
  const [integer, fraction] = text.split('.');
  const grouped = (integer || '0').replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return fraction == null ? grouped : `${grouped}.${fraction}`;
};

export const observationTime = row => {
  const iso = row?.timestamp_iso;
  return iso ? (/(Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : `${iso}Z`) : row?.timestamp;
};

// "2.18239e+3" -> "2182.39". Moves the decimal point only, so every digit the
// instrument reported is kept and nothing is rounded.
export const expandExponent = value => {
  const text = String(value ?? '').trim();
  const m = /^([+-]?)(\d*)\.?(\d*)e([+-]?\d+)$/i.exec(text);
  if (!m || !(m[2] + m[3])) return text;
  const [, sign, int, frac, exp] = m;
  let digits = int + frac;
  let point = int.length + Number(exp);
  if (point <= 0) { digits = '0'.repeat(1 - point) + digits; point = 1; }
  if (point > digits.length) digits += '0'.repeat(point - digits.length);
  const whole = digits.slice(0, point).replace(/^0+(?=\d)/, '');
  const fraction = digits.slice(point);
  return `${sign}${whole}${fraction ? `.${fraction}` : ''}`;
};
