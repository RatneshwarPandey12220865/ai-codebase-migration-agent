const test = require('node:test');
const assert = require('node:assert/strict');
const { mean, median } = require('../lib/stats');
const describe = require('../index');

test('mean', () => assert.equal(mean([1, 2, 4]), 2.33));
test('median', () => assert.equal(median([5, 1, 3, 2]), 2.5));
test('describe', () => assert.equal(describe([1, 3]).mean, 2));
