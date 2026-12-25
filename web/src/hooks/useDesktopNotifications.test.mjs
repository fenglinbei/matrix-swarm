import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(__dirname, '../..');
const esbuildBin = path.join(webRoot, 'node_modules', '.bin', 'esbuild');

// Bundle useDesktopNotifications.ts in-memory to CJS so Node can test pure exports directly
const tmpOut = path.join(os.tmpdir(), `mx-notify-test-${process.pid}.cjs`);
execFileSync(
  esbuildBin,
  [
    path.join(__dirname, 'useDesktopNotifications.ts'),
    '--bundle',
    '--platform=node',
    '--format=cjs',
    `--outfile=${tmpOut}`,
  ],
  { stdio: 'pipe' }
);

const { hasStandaloneNoGoVerdict, parseHashSwarmId } = await import(`file://${tmpOut}`);
fs.rmSync(tmpOut, { force: true });

test('hasStandaloneNoGoVerdict filters negated, markdown-emphasized, and instructional mentions', () => {
  const falsePositives = [
    'NO-GO：无',
    'NO-GO: 0',
    'NO-GO 为零',
    '0 **NO-GO**',
    '0 NO-GO, 83 passed',
    '无 **NO-GO** 阻断项',
    '未见任何 NO-GO',
    '请给出明确 **GO** 或 **NO-GO** 结论',
    '在黑板发帖 @coordinator 给出明确 `GO` 或 `NO-GO` 结论',
    '请务必输出 NO-GO 理由或 GO 结论',
    '前轮 #13 的 **NO-GO** 已全部修复',
    '已闭环上一轮 NO-GO',
    '结论：**GO**（0 blocker，NO-GO：无）',
  ];

  for (const sample of falsePositives) {
    assert.equal(
      hasStandaloneNoGoVerdict(sample, 'post'),
      false,
      `expected false for non-blocking sample: ${sample}`
    );
  }
  assert.equal(hasStandaloneNoGoVerdict('**NO-GO**', 'brief'), false);
  assert.equal(hasStandaloneNoGoVerdict('**NO-GO**', 'stall'), false);

  const realNoGos = [
    '@coordinator [done] **NO-GO** · 只读复核发现 2 处 P1 阻断',
    '审查结论：NO-GO，存在越界路径漏洞',
    'Verdict: **NO-GO** (P1 light-theme contrast failure)',
    '前轮 #13 已查看，但本轮仍为 **NO-GO**：尚余 1 项未修',
    '[done] **NO-GO**：无法通过验收',
    'NO-GO：没有修复阻断项',
    'NO-GO: 0 个用例通过，阻断合入',
  ];
  for (const sample of realNoGos) {
    assert.equal(
      hasStandaloneNoGoVerdict(sample, 'done'),
      true,
      `expected true for real NO-GO verdict: ${sample}`
    );
  }
});

test('hasStandaloneNoGoVerdict completes in <25ms on 32 KiB adversarial whitespace', () => {
  const pad = ' '.repeat(16384);
  const payload = `${pad}0 **NO-GO**${pad}NO-GO：无${pad}`;
  const t0 = performance.now();
  const res = hasStandaloneNoGoVerdict(payload, 'post');
  const elapsed = performance.now() - t0;
  assert.equal(res, false);
  assert.ok(elapsed < 25, `expected <25ms on 32 KiB whitespace, took ${elapsed.toFixed(2)}ms`);
});

test('parseHashSwarmId extracts swarmId cleanly with or without deep-jump params', () => {
  assert.equal(parseHashSwarmId('#swarm=swm_7cd52b2abec7'), 'swm_7cd52b2abec7');
  assert.equal(
    parseHashSwarmId('#swarm=swm_7cd52b2abec7&seq=14&member=visual-verifier'),
    'swm_7cd52b2abec7'
  );
  assert.equal(parseHashSwarmId('#swarm'), null);
  assert.equal(parseHashSwarmId('#quotas'), null);
});
