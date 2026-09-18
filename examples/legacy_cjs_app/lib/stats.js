'use strict';
const { sum, round } = require('./math');

exports.mean = function mean(values) {
  if (!values.length) throw new Error('mean() of empty list');
  return round(sum(values) / values.length, 2);
};

exports.median = function median(values) {
  const sorted = values.slice().sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
};
