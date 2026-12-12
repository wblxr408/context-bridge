import test from 'node:test';
import assert from 'node:assert/strict';
import dashboard from '../app/workbench/dashboard-data.js';
const { taskMetrics } = dashboard;

test('the attempt ledger charges a failed attempt and its retry once each', () => {
  const ok = { call_id: 8, state: 'succeeded', usage: {
    input_tokens: 40, output_tokens: 12, otari: { cost_usd: '0.001234' }
  }};
  const failed = { call_id: 7, state: 'failed', usage: {
    input_tokens: 100, output_tokens: 2, otari: { cost_usd: '0.012345' }
  }};
  const task = { steps: [{result: ok}], billing_attempts: [failed, ok, {call_id: 9, state: 'failed'}] };
  const stats = taskMetrics(task);
  assert.equal(stats.completedCalls, 1);
  assert.equal(stats.failedCalls, 2);
  assert.equal(stats.failedCost, '0.012345');
  assert.equal(stats.cost, '0.013579');
  assert.equal(stats.tokens, 154);
  assert.equal(stats.unknownCosts, 1);
  assert.equal(stats.unknownTokens, 1);
});

test('an empty ledger does not inherit charges from the saved steps', () => {
  const old = { steps: [{result: {usage: {input_tokens: 7, output_tokens: 2, otari: {cost_usd: '0'}}}}] };
  const current = taskMetrics({...old, billing_attempts: []});
  assert.equal(current.completedCalls, 0);
  assert.equal(current.cost, null);
  assert.equal(current.tokens, null);
  const legacy = taskMetrics(old);
  assert.equal(legacy.completedCalls, 1);
  assert.equal(legacy.failedCalls, 0);
  assert.equal(legacy.tokens, 9);
  assert.equal(legacy.cost, '0.000000');
});
