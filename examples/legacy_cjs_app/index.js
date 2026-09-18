'use strict';
const path = require('path');
const stats = require('./lib/stats');

function describe(values) {
  return { mean: stats.mean(values), median: stats.median(values), source: path.basename(__filename) };
}

module.exports = describe;
