'use strict';

function sum(values) {
  return values.reduce((acc, v) => acc + v, 0);
}

function round(value, digits) {
  const f = Math.pow(10, digits || 0);
  return Math.round(value * f) / f;
}

module.exports = { sum, round };
