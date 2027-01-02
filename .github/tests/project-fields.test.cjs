'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { readFileSync, mkdtempSync, mkdirSync, writeFileSync, rmSync } = require('node:fs');
const { join } = require('node:path');
const { tmpdir } = require('node:os');
const { verifySource, validateEvent, readEvent, resolveUpdate, updateDate } = require('../scripts/project-fields.cjs');

function fixture(event = 'pull_request_target', action = 'opened') {
  const run = {
    path: '.github/workflows/project-fields.yml',
    workflow_id: 266665089,
    event, status: 'completed', conclusion: 'success', id: 123, run_attempt: 1,
    repository: { full_name: 'aletheia-works/vivarium' },
    head_repository: { full_name: 'someone/vivarium' },
    head_branch: 'contributor/feature',
    display_title: 'Project field event 123 (' + event + ':' + action + ')',
  };
  const context = { repo: { owner: 'aletheia-works', repo: 'vivarium' },
    ref: 'refs/heads/main', eventName: 'workflow_run', payload: { workflow_run: run } };
  const data = { event, action, number: '42', node: 'PR_42', run: '123', attempt: '1' };
  const pr = { number: 42, node_id: 'PR_42', base: { ref: 'main', repo: { full_name: 'aletheia-works/vivarium' } },
    created_at: '2027-01-01T23:59:00Z', merged: true, merged_at: '2027-01-02T04:00:00Z' };
  const issue = { number: 42, node_id: 'PR_42', repository_url: 'https://api.github.com/repos/aletheia-works/vivarium',
    created_at: '2027-01-01T23:59:00Z', state: 'closed', state_reason: 'completed', closed_at: '2027-01-02T04:00:00Z' };
  const artifact = { name: 'project-event-123-1', expired: false, size_in_bytes: 123 };
  const github = { rest: {
    actions: { getWorkflowRun: async () => ({ data: { ...run } }),
      listWorkflowRunArtifacts: async () => ({ data: { total_count: 1, artifacts: [artifact] } }) },
    pulls: { get: async (params) => { assert.equal(params.pull_number, 42); return { data: pr }; } },
    issues: { get: async (params) => { assert.equal(params.issue_number, 42); return { data: issue }; } },
  } };
  return { context, run, data, github, pr, issue, artifact };
}
test('fork target event is accepted for the exact trusted workflow and artifact', async () => {
  const f = fixture();
  assert.equal(await verifySource(f.github, f.context), 'project-event-123-1');
  assert.deepEqual(await resolveUpdate(f.github, f.context, f.data),
    { content: 'PR_42', field: 'Started At', date: '2027-01-01' });
});
test('merged PR uses the canonical merged date', async () => {
  const f = fixture('pull_request_target', 'closed');
  assert.equal((await resolveUpdate(f.github, f.context, f.data)).field, 'Merged At');
  f.pr.merged = false;
  assert.equal(await resolveUpdate(f.github, f.context, f.data), null);
});
test('issue opened and completed dates use UTC; other closures skip', async () => {
  let f = fixture('issues', 'opened');
  assert.deepEqual(await resolveUpdate(f.github, f.context, f.data),
    { content: 'PR_42', field: 'Opened At', date: '2027-01-01' });
  f = fixture('issues', 'closed');
  assert.deepEqual(await resolveUpdate(f.github, f.context, f.data),
    { content: 'PR_42', field: 'Closed At', date: '2027-01-02' });
  f.issue.state_reason = 'not_planned';
  assert.equal(await resolveUpdate(f.github, f.context, f.data), null);
  f.issue.state_reason = 'completed'; f.issue.state = 'open';
  assert.equal(await resolveUpdate(f.github, f.context, f.data), null);
});
for (const [name, change] of [
  ['foreign workflow', f => f.run.workflow_id = 123],
  ['foreign path', f => f.run.path = '.github/workflows/other.yml'],
  ['foreign receiver ref', f => f.context.ref = 'refs/heads/other'],
  ['failed relay', f => f.run.conclusion = 'failure'],
  ['untrusted PR event', f => f.run.event = 'pull_request'],
  ['foreign run repository', f => f.run.repository.full_name = 'attacker/vivarium'],
  ['expired artifact', f => f.artifact.expired = true],
  ['oversized artifact', f => f.artifact.size_in_bytes = 4097],
  ['rerun race', f => f.github.rest.actions.getWorkflowRun = async () => ({ data: { ...f.run, run_attempt: 2 } })],
]) test('reject ' + name, async () => {
  const f = fixture(); change(f);
  await assert.rejects(verifySource(f.github, f.context));
});
for (const [name, change] of [
  ['wrong run', f => f.data.run = '124'],
  ['wrong attempt', f => f.data.attempt = '2'],
  ['arbitrary project field', f => f.data.field = 'Status'],
  ['forged event number', f => f.data.number = '1; echo surprise'],
  ['wrong title', f => f.run.display_title = 'untrusted PR title'],
]) test('reject ' + name, () => {
  const f = fixture(); change(f);
  assert.throws(() => validateEvent(f.data, f.context));
});
test('reject foreign or mismatched PR identity and invalid timestamp', async () => {
  const f = fixture();
  f.pr.base.ref = 'other';
  await assert.rejects(resolveUpdate(f.github, f.context, f.data));
  f.pr.base.ref = 'main'; f.pr.node_id = 'PR_43';
  await assert.rejects(resolveUpdate(f.github, f.context, f.data));
  f.pr.node_id = f.data.node; f.pr.created_at = '2027-02-30T00:00:00Z';
  await assert.rejects(resolveUpdate(f.github, f.context, f.data));
});
test('issue lookup must not target a pull request', async () => {
  const f = fixture('issues');
  f.issue.pull_request = {};
  await assert.rejects(resolveUpdate(f.github, f.context, f.data));
});
test('artifact reader accepts exactly one data file', () => {
  const f = fixture(), dir = mkdtempSync(join(tmpdir(), 'project-event-'));
  try {
    const sub = join(dir, 'project-event'); mkdirSync(sub);
    writeFileSync(join(sub, 'project-event.json'), JSON.stringify(f.data));
    assert.deepEqual(readEvent(dir, f.context), f.data);
    writeFileSync(join(sub, 'extra'), 'unexpected');
    assert.throws(() => readEvent(dir, f.context));
  } finally { rmSync(dir, { recursive: true, force: true }); }
});
test('target project, field, item and date readback are verified', async () => {
  const update = { content: 'PR_42', field: 'Started At', date: '2027-01-01' };
  let calls = 0;
  const github = { graphql: async (query, args) => {
    calls++;
    if (calls === 1) {
      assert.match(query, /organization\(login: "aletheia-works"\).*projectV2\(number: 1\)/);
      return { organization: { projectV2: { id: 'P1', number: 1, fields: { nodes: [
        { id: 'F1', name: 'Started At', dataType: 'DATE' },
      ] } } } };
    }
    if (calls === 2) {
      assert.deepEqual(args, { project: 'P1', content: 'PR_42' });
      return { addProjectV2ItemById: { item: { id: 'I1', content: { id: 'PR_42' } } } };
    }
    assert.deepEqual(args, { project: 'P1', item: 'I1', field: 'F1', date: '2027-01-01', name: 'Started At' });
    return { updateProjectV2ItemFieldValue: { projectV2Item: { id: 'I1', fieldValueByName: { date: update.date } } } };
  } };
  await updateDate(github, update);
  assert.equal(calls, 3);
  await assert.rejects(updateDate(github, { ...update, field: 'Status' }));
  assert.equal(calls, 3);
});
test('source has no secrets, checkout or privileged token; receiver only mutates after validation', () => {
  const source = readFileSync(join(__dirname, '../workflows/project-fields.yml'), 'utf8');
  const release = readFileSync(join(__dirname, '../workflows/release.yml'), 'utf8').split('\n  project-fields:')[1];
  assert.match(source, /permissions: \{\}/);
  assert.match(source, /branches: \[main\]/);
  assert.doesNotMatch(source, /secrets\.|checkout@|id-token:|PROJECTS_TOKEN/);
  assert.match(release, /permission-organization-projects: write/);
  assert.match(release, /repositories: vivarium/);
  assert.ok(release.indexOf('Verify event workflow and artifact') < release.indexOf('Mint scoped Projects token'));
  assert.ok(release.indexOf('Resolve canonical project update') < release.indexOf('Mint scoped Projects token'));
  assert.doesNotMatch(release, /PROJECTS_TOKEN|private-key|head_sha/);
});
