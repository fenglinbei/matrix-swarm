import assert from 'node:assert/strict';
import test from 'node:test';

import {
  getVisualStatus,
  hasCritAlert,
  hasWarnAlert,
  isAiQuotaAlert,
  isHostHealthAlert,
  severityRank,
} from './format.ts';

function makeNode(alerts = [], status = 'online') {
  return {
    id: 'dev-laptop',
    slot_code: 'N03',
    display_name: 'dev-laptop',
    role: 'workstation',
    os: 'linux',
    arch: 'x86_64',
    status,
    active_alerts: alerts,
  };
}

function makeAlert(metric, severity, status = 'firing') {
  return {
    id: 1,
    node_id: 'dev-laptop',
    node_name: 'dev-laptop',
    slot_code: 'N03',
    rule_id: `rule_${metric}`,
    metric,
    severity,
    status,
    message: `${metric} alert`,
    started_at: 1700000000,
  };
}

test('ai_quota_* alerts do not turn healthy host cards red or yellow', () => {
  const aiCrit = makeAlert('ai_quota_codex', 'crit', 'firing');
  const aiWarn = makeAlert('ai_quota_claude', 'warn', 'firing');

  assert.equal(isAiQuotaAlert(aiCrit), true);
  assert.equal(isHostHealthAlert(aiCrit), false);

  const node = makeNode([aiCrit, aiWarn], 'online');
  assert.equal(hasCritAlert(node), false);
  assert.equal(hasWarnAlert(node), false);
  assert.equal(getVisualStatus(node), 'ok');
  assert.equal(severityRank(node), 3);
});

test('hardware alerts still drive host card warn/crit visual status accurately', () => {
  const aiCrit = makeAlert('ai_quota_codex', 'crit', 'firing');
  const diskWarn = makeAlert('disk_pct', 'warn', 'firing');
  const diskCrit = makeAlert('disk_pct', 'crit', 'firing');

  const warnNode = makeNode([aiCrit, diskWarn], 'online');
  assert.equal(isHostHealthAlert(diskWarn), true);
  assert.equal(hasCritAlert(warnNode), false);
  assert.equal(hasWarnAlert(warnNode), true);
  assert.equal(getVisualStatus(warnNode), 'warn');
  assert.equal(severityRank(warnNode), 1);

  const critNode = makeNode([aiCrit, diskCrit], 'online');
  assert.equal(hasCritAlert(critNode), true);
  assert.equal(getVisualStatus(critNode), 'crit');
  assert.equal(severityRank(critNode), 0);
});
