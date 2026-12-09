// Instruments and measurement labels shared by Observations and Developers.
export const INSTRUMENTS = [
  { id: 'SMPS', name: 'Particle number', device: 'SMPS', column: 'Total Concentration (#/cm³)' },
  { id: 'NEPH-PM25', name: 'Fine particles', device: 'nephelometer', column: 'PM2.5 (µg/m³)' },
  { id: 'NO2-CAPS', name: 'Nitrogen dioxide', device: 'CAPS', column: 'Concentration' },
  { id: 'BC-MA200', name: 'Black carbon', device: 'MA200', column: 'IR BCc' },
  { id: 'CO2-LICOR', name: 'Carbon dioxide', device: 'LI-COR', column: 'CO2_(umol_mol-1)' },
];
export const SMPS_BELOW_20_NM = 'Particle number below 20 nm (#/cm³)';

const KNOWN = {
  'Total Concentration (#/cm³)': ['Total concentration', 'particles/cm³', 0],
  [SMPS_BELOW_20_NM]: ['Particle number below 20 nm', 'particles/cm³', 0],
  'Median (nm)': ['Median diameter', 'nm', 1], 'Mean (nm)': ['Mean diameter', 'nm', 1],
  'Geo. Mean (nm)': ['Geometric mean diameter', 'nm', 1], 'Mode (nm)': ['Mode diameter', 'nm', 1],
  'PM2.5 (µg/m³)': ['PM2.5', 'µg/m³', 1], Concentration: ['NO₂ concentration', 'ppb', 1],
  'IR BCc': ['IR BCc', 'ng/m³', 0], 'IR BC1': ['IR BC1', 'ng/m³', 0], 'IR BC2': ['IR BC2', 'ng/m³', 0],
  'CO2_(umol_mol-1)': ['CO₂', 'ppm', 1], 'H2O_(mmol_mol-1)': ['H₂O', 'mmol/mol', 2],
};
export const measMeta = column => {
  const k = KNOWN[column];
  return k ? { label: k[0], unit: k[1], d: k[2] } : { label: String(column).replaceAll('cm�', 'cm³'), unit: '', d: 2 };
};
