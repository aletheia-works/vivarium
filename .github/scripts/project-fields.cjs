'use strict';

const { lstatSync, readFileSync, readdirSync } = require('node:fs');
const { join } = require('node:path');

const repo = { owner: 'aletheia-works', repo: 'vivarium' };
const fullName = 'aletheia-works/vivarium';
const workflowPath = '.github/workflows/project-fields.yml';
const workflowId = 266665089;
const eventNames = ['pull_request_target', 'issues'];
const actions = ['opened', 'closed'];
const fields = ['Started At', 'Merged At', 'Opened At', 'Closed At'];

function positiveInteger(value) {
  return typeof value === 'string' && /^[1-9][0-9]*$/.test(value) &&
    Number.isSafeInteger(Number(value));
}

function assertReceiver(context) {
  if (context.repo.owner !== repo.owner || context.repo.repo !== repo.repo ||
      context.ref !== 'refs/heads/main' || context.eventName !== 'workflow_run') {
    throw new Error('Unexpected Projects receiver.');
  }
  const run = context.payload.workflow_run;
  if (!run || run.path !== workflowPath || run.workflow_id !== workflowId ||
      !eventNames.includes(run.event) || run.conclusion !== 'success' ||
      run.status !== 'completed' || run.repository?.full_name !== fullName ||
      !positiveInteger(String(run.id)) || !positiveInteger(String(run.run_attempt))) {
    throw new Error('Unexpected Projects source workflow.');
  }
  return run;
}

async function verifySource(github, context) {
  const run = assertReceiver(context);
  const { data: live } = await github.rest.actions.getWorkflowRun({ ...repo, run_id: run.id });
  assertReceiver({ ...context, repo: context.repo, ref: context.ref,
    eventName: context.eventName, payload: { workflow_run: live } });
  if (live.id !== run.id || live.run_attempt !== run.run_attempt ||
      live.event !== run.event || live.display_title !== run.display_title) {
    throw new Error('Projects source run changed.');
  }
  const name = 'project-event-' + run.id + '-' + run.run_attempt;
  const { data } = await github.rest.actions.listWorkflowRunArtifacts({
    ...repo, run_id: run.id, name,
  });
  if (data.total_count !== 1 || data.artifacts.length !== 1 ||
      data.artifacts[0].name !== name || data.artifacts[0].expired !== false ||
      !Number.isSafeInteger(data.artifacts[0].size_in_bytes) ||
      data.artifacts[0].size_in_bytes <= 0 || data.artifacts[0].size_in_bytes > 4096) {
    throw new Error('Missing or ambiguous Projects source artifact.');
  }
  return name;
}

function validateEvent(event, context) {
  const run = assertReceiver(context);
  if (!event || typeof event !== 'object' || Array.isArray(event) ||
      Object.keys(event).sort().join(',') !== 'action,attempt,event,node,number,run' ||
      event.event !== run.event || !actions.includes(event.action) ||
      event.run !== String(run.id) || event.attempt !== String(run.run_attempt) ||
      !positiveInteger(event.number) || typeof event.node !== 'string' ||
      !/^[A-Za-z0-9_+/=-]{1,128}$/.test(event.node) ||
      run.display_title !== 'Project field event ' + run.id + ' (' + event.event + ':' + event.action + ')') {
    throw new Error('Invalid Projects event identity.');
  }
  return event;
}

function readEvent(temp, context) {
  const dir = join(temp, 'project-event');
  if (!lstatSync(dir).isDirectory() || readdirSync(dir).join(',') !== 'project-event.json') {
    throw new Error('Unexpected Projects artifact contents.');
  }
  const path = join(dir, 'project-event.json');
  const stat = lstatSync(path);
  if (!stat.isFile() || stat.size <= 0 || stat.size > 4096) {
    throw new Error('Unexpected Projects event file.');
  }
  return validateEvent(JSON.parse(readFileSync(path, 'utf8')), context);
}

function dateOf(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value) ||
      !Number.isFinite(Date.parse(value)) || new Date(value).toISOString().slice(0,19) !== value.slice(0,19)) {
    throw new Error('Invalid canonical event timestamp.');
  }
  return value.slice(0, 10);
}

async function resolveUpdate(github, context, event) {
  validateEvent(event, context);
  const number = Number(event.number);
  let record, field, timestamp;
  if (event.event === 'pull_request_target') {
    ({ data: record } = await github.rest.pulls.get({ ...repo, pull_number: number }));
    if (record.base?.repo?.full_name !== fullName || record.base?.ref !== 'main' ||
        record.number !== number || record.node_id !== event.node) {
      throw new Error('PR identity or base changed.');
    }
    if (event.action === 'closed' && !record.merged) return null;
    field = event.action === 'opened' ? 'Started At' : 'Merged At';
    timestamp = event.action === 'opened' ? record.created_at : record.merged_at;
  } else {
    ({ data: record } = await github.rest.issues.get({ ...repo, issue_number: number }));
    if (record.repository_url !== 'https://api.github.com/repos/' + fullName ||
        record.pull_request || record.number !== number || record.node_id !== event.node) {
      throw new Error('Issue identity changed.');
    }
    if (event.action === 'closed' && (record.state !== 'closed' || record.state_reason !== 'completed')) return null;
    field = event.action === 'opened' ? 'Opened At' : 'Closed At';
    timestamp = event.action === 'opened' ? record.created_at : record.closed_at;
  }
  return { content: record.node_id, field, date: dateOf(timestamp) };
}

async function updateDate(github, update) {
  if (!update || typeof update.content !== 'string' ||
      !/^[A-Za-z0-9_+/=-]{1,128}$/.test(update.content) || !fields.includes(update.field) ||
      typeof update.date !== 'string' || dateOf(update.date + 'T00:00:00Z') !== update.date) {
    throw new Error('Invalid canonical project update.');
  }
  const data = await github.graphql(
    'query { organization(login: "aletheia-works") { projectV2(number: 1) { id number fields(first: 100) { nodes { ... on ProjectV2Field { id name dataType } } } } } }',
  );
  const project = data.organization?.projectV2;
  const matching = project?.fields?.nodes?.filter(f => f?.name === update.field && f.dataType === 'DATE');
  if (!project?.id || project.number !== 1 || matching?.length !== 1 || !matching[0].id) {
    throw new Error('Project or date field missing or ambiguous.');
  }
  const added = await github.graphql(
    'mutation($project: ID!, $content: ID!) { addProjectV2ItemById(input: { projectId: $project, contentId: $content }) { item { id content { ... on Issue { id } ... on PullRequest { id } } } } }',
    { project: project.id, content: update.content },
  );
  const item = added.addProjectV2ItemById?.item;
  if (!item?.id || item.content?.id !== update.content) throw new Error('Unexpected project item.');
  const changed = await github.graphql(
    'mutation($project: ID!, $item: ID!, $field: ID!, $date: Date!, $name: String!) { updateProjectV2ItemFieldValue(input: { projectId: $project, itemId: $item, fieldId: $field, value: { date: $date } }) { projectV2Item { id fieldValueByName(name: $name) { ... on ProjectV2ItemFieldDateValue { date } } } } }',
    { project: project.id, item: item.id, field: matching[0].id, date: update.date, name: update.field },
  );
  const result = changed.updateProjectV2ItemFieldValue?.projectV2Item;
  if (result?.id !== item.id || result.fieldValueByName?.date !== update.date) {
    throw new Error('Project date readback failed.');
  }
}

module.exports = { verifySource, validateEvent, readEvent, resolveUpdate, updateDate };
