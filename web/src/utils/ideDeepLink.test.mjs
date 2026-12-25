import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildIdeFileDeepLink,
  buildIdeWorkspaceDeepLink,
  buildSshTerminalCommand,
  decodeGitDiffPath,
  extractFirstChangedLine,
  isValidSshHost,
  joinSafeRelativePath,
  normalizeIdePath,
  parseGitDiffHeaderPaths,
  resolveMemberWorkspaceTarget,
  resolveSshHost,
  resolveSwarmRepoTarget,
} from './ideDeepLink.ts';

test('supports all 4 editor schemes and both open modes', () => {
  const path = '/workspace/demo-repo';
  const expected = {
    vscode: 'vscode://vscode-remote/ssh-remote+dev-laptop/workspace/demo-repo',
    antigravity:
      'antigravity://vscode-remote/ssh-remote+dev-laptop/workspace/demo-repo',
    cursor: 'cursor://vscode-remote/ssh-remote+dev-laptop/workspace/demo-repo',
    windsurf: 'windsurf://vscode-remote/ssh-remote+dev-laptop/workspace/demo-repo',
  };

  for (const [ide, uri] of Object.entries(expected)) {
    const res = buildIdeWorkspaceDeepLink(path, 'dev-laptop', { ide, mode: 'remote-ssh' });
    assert.equal(res.ok, true);
    assert.equal(res.uri, uri);
    assert.equal(res.sshHost, 'dev-laptop');
  }

  const local = buildIdeWorkspaceDeepLink(path, 'dev-laptop', {
    ide: 'cursor',
    mode: 'local-file',
  });
  assert.equal(local.ok, true);
  assert.equal(local.uri, 'cursor://file/workspace/demo-repo');
  assert.equal(local.sshHost, null);
});

test('uses custom sshHostAliases by node_id when configured', () => {
  const prefs = {
    ide: 'vscode',
    mode: 'remote-ssh',
    sshHostAliases: { 'dev-laptop': 'jl-lan.local', 'gpu-box-01': 'fl_01' },
  };
  assert.equal(resolveSshHost('dev-laptop', prefs), 'jl-lan.local');
  assert.equal(resolveSshHost('gpu-cluster', prefs), 'gpu-cluster');

  const res = buildIdeWorkspaceDeepLink('/home/dev/repo', 'dev-laptop', prefs);
  assert.equal(res.ok, true);
  assert.equal(res.uri, 'vscode://vscode-remote/ssh-remote+jl-lan.local/home/dev/repo');
});

test('strictly rejects unsafe sshHost values', () => {
  const badHosts = [
    '',
    'dev-laptop;rm -rf /',
    'user@dev-laptop',
    'dev-laptop:22',
    'dev-laptop/evil',
    'dev-laptop?a=1',
    'dev-laptop#frag',
    'dev-laptop space',
    '-oProxyCommand=id',
    '--version',
    '.',
    '..',
    'dev-laptop\n',
    '主机',
  ];

  for (const bad of badHosts) {
    assert.equal(isValidSshHost(bad), false, `expected invalid sshHost: ${JSON.stringify(bad)}`);
    const res = buildIdeWorkspaceDeepLink('/home/dev/repo', bad, { mode: 'remote-ssh' });
    assert.equal(res.ok, false, `expected URI refusal for sshHost: ${JSON.stringify(bad)}`);
    assert.equal(buildSshTerminalCommand(bad, '/home/dev/repo'), null);
  }

  for (const good of ['dev-laptop', 'gpu-box-01', 'gpu-cluster', 'win', 'mac', 'gpu-01.lab_2']) {
    assert.equal(isValidSshHost(good), true, `expected valid sshHost: ${good}`);
  }

  // Also reject unsafe sshHostAliases injected directly via prefs
  const aliasInjection = buildIdeWorkspaceDeepLink('/home/dev/repo', 'dev-laptop', {
    mode: 'remote-ssh',
    sshHostAliases: { 'dev-laptop': 'jl;whoami' },
  });
  assert.equal(aliasInjection.ok, false);
});

test('normalizes POSIX and Windows drive paths and encodes special chars per segment', () => {
  const win1 = normalizeIdePath('y:\\kaggle');
  assert.ok(win1);
  assert.equal(win1.isWindowsDrive, true);
  assert.equal(win1.uriPath, '/y:/kaggle');
  assert.equal(win1.encodedPath, '/y:/kaggle');
  assert.equal(win1.displayPath, 'y:\\kaggle');

  const win2 = buildIdeWorkspaceDeepLink('C:\\Users\\Alice Bob\\项目 #1?a=b%20', 'win', {
    ide: 'vscode',
    mode: 'remote-ssh',
  });
  assert.equal(win2.ok, true);
  assert.equal(
    win2.uri,
    'vscode://vscode-remote/ssh-remote+win/C:/Users/Alice%20Bob/%E9%A1%B9%E7%9B%AE%20%231%3Fa%3Db%2520'
  );

  const winRoot = buildIdeWorkspaceDeepLink('y:\\', 'win', {
    ide: 'antigravity',
    mode: 'local-file',
  });
  assert.equal(winRoot.ok, true);
  assert.equal(winRoot.uri, 'antigravity://file/y:/');

  const posixSpecial = buildIdeWorkspaceDeepLink(
    '/home/dev/work dir/a#b?c=1%d/中文文件',
    'gpu-box-01',
    { ide: 'windsurf', mode: 'remote-ssh' }
  );
  assert.equal(posixSpecial.ok, true);
  assert.equal(
    posixSpecial.uri,
    'windsurf://vscode-remote/ssh-remote+gpu-box-01/home/dev/work%20dir/a%23b%3Fc%3D1%25d/%E4%B8%AD%E6%96%87%E6%96%87%E4%BB%B6'
  );

  // Rejects relative, control chars, NUL, and '..' base paths
  assert.equal(normalizeIdePath(''), null);
  assert.equal(normalizeIdePath('   '), null);
  assert.equal(normalizeIdePath('relative/path'), null);
  assert.equal(normalizeIdePath('/home/dev/../etc'), null);
  assert.equal(normalizeIdePath('/home/dev/bad\0path'), null);
  assert.equal(normalizeIdePath('/home/dev/bad\npath'), null);
});

test('joinSafeRelativePath blocks empty, absolute overrides, control chars, and traversal', () => {
  assert.equal(
    joinSafeRelativePath('/home/dev/repo', 'web/src/App.tsx'),
    '/home/dev/repo/web/src/App.tsx'
  );
  assert.equal(
    joinSafeRelativePath('/home/dev/repo', './web/src/foo..bar.ts'),
    '/home/dev/repo/web/src/foo..bar.ts'
  );
  assert.equal(
    joinSafeRelativePath('y:\\kaggle', 'src/train.py'),
    'y:\\kaggle\\src\\train.py'
  );
  assert.equal(
    joinSafeRelativePath('y:\\kaggle', 'src\\nested\\eval.py'),
    'y:\\kaggle\\src\\nested\\eval.py'
  );

  const rejected = [
    '',
    '   ',
    '.',
    './',
    '/etc/passwd',
    '/dev/null',
    '\\Windows\\System32\\cmd.exe',
    'C:\\secret.txt',
    'c:secret.txt',
    'file:///etc/passwd',
    '..',
    '../secret',
    '..\\secret',
    'web/../../etc/passwd',
    'web/src/..\\..\\secret',
    'web/src/a\0b.ts',
    'web/src/a\nb.ts',
    'web/src/a\tb.ts',
  ];
  for (const rel of rejected) {
    assert.equal(
      joinSafeRelativePath('/home/dev/repo', rel),
      null,
      `expected rejection for relative path: ${JSON.stringify(rel)}`
    );
    const fileRes = buildIdeFileDeepLink('/home/dev/repo', rel, 'dev-laptop', 12);
    assert.equal(fileRes.ok, false, `expected file link rejection for: ${JSON.stringify(rel)}`);
  }
});

test('resolveMemberWorkspaceTarget respects lifecycle and home_node binding', () => {
  const activeSwarm = {
    status: 'active',
    home_node: 'dev-laptop',
    repo_root: '/workspace/demo-repo',
  };
  const pausedSwarm = { ...activeSwarm, status: 'paused' };
  const completedSwarm = { ...activeSwarm, status: 'completed' };
  const archivedSwarm = { ...activeSwarm, status: 'archived' };

  const liveWorktreeMember = {
    node_id: 'gpu-box-01',
    workspace_mode: 'worktree',
    worktree_path: '/home/dev/worktrees/slice-2',
    state: 'working',
  };

  assert.deepEqual(resolveMemberWorkspaceTarget(liveWorktreeMember, activeSwarm), {
    available: true,
    nodeId: 'gpu-box-01',
    path: '/home/dev/worktrees/slice-2',
    kind: 'worktree',
    label: '打开 Worktree',
  });

  assert.deepEqual(resolveMemberWorkspaceTarget(liveWorktreeMember, pausedSwarm), {
    available: true,
    nodeId: 'gpu-box-01',
    path: '/home/dev/worktrees/slice-2',
    kind: 'worktree',
    label: '打开 Worktree',
  });

  // Killed worktree member MUST NOT link to deleted worktree_path
  const killedTarget = resolveMemberWorkspaceTarget(
    { ...liveWorktreeMember, state: 'killed' },
    activeSwarm
  );
  assert.deepEqual(killedTarget, {
    available: true,
    nodeId: 'dev-laptop',
    path: '/workspace/demo-repo',
    kind: 'repo_fallback',
    label: '打开主仓',
    hint: '临时 Worktree 已回收，改为打开集成主仓',
  });

  // Completed & archived swarms MUST fall back to home_node + repo_root
  for (const closed of [completedSwarm, archivedSwarm]) {
    const t = resolveMemberWorkspaceTarget(liveWorktreeMember, closed);
    assert.equal(t.available, true);
    assert.equal(t.nodeId, 'dev-laptop');
    assert.equal(t.path, '/workspace/demo-repo');
    assert.equal(t.kind, 'repo_fallback');
    assert.equal(t.label, '打开主仓');
    assert.equal(t.hint, '临时 Worktree 已回收，改为打开集成主仓');
  }

  // Reclaimed worktree with empty repo_root is unavailable
  const noRepoFallback = resolveMemberWorkspaceTarget(
    { ...liveWorktreeMember, state: 'killed' },
    { status: 'active', home_node: 'dev-laptop', repo_root: '' }
  );
  assert.equal(noRepoFallback.available, false);
  assert.equal(noRepoFallback.kind, 'unavailable');

  // Cross-host inherit member MUST bind repo_root to swarm.home_node, NOT member.node_id
  const remoteVerifier = {
    node_id: 'win',
    workspace_mode: 'inherit',
    worktree_path: null,
    state: 'waiting',
  };
  assert.deepEqual(resolveMemberWorkspaceTarget(remoteVerifier, activeSwarm), {
    available: true,
    nodeId: 'dev-laptop',
    path: '/workspace/demo-repo',
    kind: 'repo',
    label: '打开主仓',
  });

  assert.deepEqual(resolveSwarmRepoTarget(activeSwarm), {
    available: true,
    nodeId: 'dev-laptop',
    path: '/workspace/demo-repo',
    kind: 'repo',
    label: '打开主仓',
  });
  assert.equal(resolveSwarmRepoTarget({ home_node: 'dev-laptop', repo_root: '' }).available, false);
});

test('extractFirstChangedLine and buildIdeFileDeepLink parse hunk headers accurately', () => {
  assert.equal(
    extractFirstChangedLine([
      'diff --git a/src/a.ts b/src/a.ts',
      '--- a/src/a.ts',
      '+++ b/src/a.ts',
      '@@ -10,4 +42,7 @@ export function foo() {',
      '+const x = 1;',
      '@@ -80,2 +115,3 @@',
    ]),
    42
  );
  assert.equal(extractFirstChangedLine(['@@ -1 +1 @@']), 1);
  assert.equal(extractFirstChangedLine(['@@ -1,3 +0,0 @@']), 1);
  assert.equal(extractFirstChangedLine(['Binary files differ']), 1);
  assert.equal(extractFirstChangedLine([]), 1);

  const remoteFile = buildIdeFileDeepLink(
    '/home/dev/my repo',
    'web/src/组件 #1.tsx',
    'dev-laptop',
    42,
    { ide: 'cursor', mode: 'remote-ssh' }
  );
  assert.equal(remoteFile.ok, true);
  assert.equal(
    remoteFile.uri,
    'cursor://vscode-remote/ssh-remote+dev-laptop/home/dev/my%20repo/web/src/%E7%BB%84%E4%BB%B6%20%231.tsx:42:1'
  );

  const localFile = buildIdeFileDeepLink('y:\\kaggle', 'src/train.py', 'win', 18, {
    ide: 'vscode',
    mode: 'local-file',
  });
  assert.equal(localFile.ok, true);
  assert.equal(localFile.uri, 'vscode://file/y:/kaggle/src/train.py:18:1');
});

test('buildSshTerminalCommand generates safe POSIX and Windows commands', () => {
  assert.equal(
    buildSshTerminalCommand('dev-laptop', '/workspace/demo-repo'),
    `ssh -t dev-laptop "cd '/workspace/demo-repo' && exec \\$SHELL -l"`
  );
  assert.equal(
    buildSshTerminalCommand('gpu-box-01', "/home/dev/bob's repo/$dir"),
    `ssh -t gpu-box-01 "cd '/home/dev/bob'\\''s repo/\\$dir' && exec \\$SHELL -l"`
  );
  assert.equal(
    buildSshTerminalCommand('win', 'y:\\kaggle'),
    `ssh -t win 'cd /d "y:\\kaggle" && cmd'`
  );
  assert.equal(
    buildSshTerminalCommand('win', 'C:/Users/Alice/proj'),
    `ssh -t win 'cd /d "C:\\Users\\Alice\\proj" && cmd'`
  );
  assert.equal(
    buildSshTerminalCommand('win', 'C:\\Projects\\$MX_PATH_FRAGMENT\\Docs'),
    `ssh -t win 'cd /d "C:\\Projects\\$MX_PATH_FRAGMENT\\Docs" && cmd'`
  );
  assert.equal(
    buildSshTerminalCommand('win', 'D:\\'),
    `ssh -t win 'cd /d "D:\\" && cmd'`
  );
  assert.equal(buildSshTerminalCommand('win', 'C:\\bad"quote'), null);
  assert.equal(buildSshTerminalCommand('win', "C:\\bad'quote"), null);
  assert.equal(buildSshTerminalCommand('win', 'C:\\Users\\%USERNAME%\\proj'), null);
});

test('decodeGitDiffPath and parseGitDiffHeaderPaths handle spaces, trailing TABs, and octal UTF-8 quotes', () => {
  assert.equal(decodeGitDiffPath('b/web/src/file with space.ts\t'), 'web/src/file with space.ts');
  assert.equal(
    decodeGitDiffPath('b/web/src/file with space.ts\t2026-12-25 20:00:00 +0800'),
    'web/src/file with space.ts'
  );
  assert.equal(
    decodeGitDiffPath('"b/web/src/\\344\\270\\255\\346\\226\\207 \\"quote\\".tsx"\t'),
    'web/src/中文 "quote".tsx'
  );
  assert.equal(decodeGitDiffPath('/dev/null\t'), '/dev/null');
  // Pure git `rename to b/new.txt` has NO diff a/ or b/ prefix -> stripDiffPrefix: false preserves leading `b/`
  assert.equal(decodeGitDiffPath('b/new.txt', { stripDiffPrefix: false }), 'b/new.txt');
  assert.equal(
    decodeGitDiffPath('"b/\\346\\226\\260\\346\\226\\207\\344\\273\\266.ts"', {
      stripDiffPrefix: false,
    }),
    'b/新文件.ts'
  );

  assert.deepEqual(
    parseGitDiffHeaderPaths('diff --git a/my dir/my b/file.png b/my dir/my b/file.png'),
    { aPath: 'my dir/my b/file.png', bPath: 'my dir/my b/file.png' }
  );
  assert.deepEqual(
    parseGitDiffHeaderPaths(
      'diff --git "a/docs/\\346\\226\\271\\346\\241\\210 A.md" "b/docs/\\346\\226\\271\\346\\241\\210 A.md"'
    ),
    { aPath: 'docs/方案 A.md', bPath: 'docs/方案 A.md' }
  );
});
