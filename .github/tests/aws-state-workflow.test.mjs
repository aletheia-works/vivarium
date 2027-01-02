import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { test } from 'node:test';

const read = (name) =>
  readFileSync(
    new URL(`../workflows/${name}.yml`, import.meta.url),
    'utf8',
  ).replace(/\r\n/g, '\n');
const apply = read('aws-terraform-apply');
const backup = apply.split('\n  backup:\n')[1];
const applyJob = apply
  .split('\n  apply:\n')[1]
  .split('\n  request-backup:\n')[0];
const plan = read('aws-terraform-plan');

test('workflow and documentation-only merge cannot start AWS Apply', () => {
  const push = apply.split('\n  push:\n')[1].split('\n  schedule:\n')[0];
  assert.match(push, /- 'infra\/aws\/\*\*'/);
  assert.match(push, /- '!infra\/aws\/README.md'/);
  assert.doesNotMatch(push, /\.github\/workflows\/aws-terraform-apply/);
  assert.match(push, /src\/layer3_previews\/\*\*/);
  assert.match(plan.split('permissions:')[0], /src\/layer3_previews\/\*\*/);
  assert.match(apply, /default: verify-apply/);
  assert.match(
    applyJob,
    /github\.ref == 'refs\/heads\/main' && github\.run_attempt == 1/,
  );
  assert.match(applyJob, /\["apply", "verify-apply"\]/);
  assert.doesNotMatch(
    applyJob.split('permissions:')[0],
    /schedule|inputs\.operation == 'backup'/,
  );
});

test('AWS Backup never assumes AWS credentials and uses the exact event', () => {
  assert.match(backup, /github\.event\.schedule == '45 3 \* \* 1'/);
  assert.match(backup, /inputs\.operation == 'backup'/);
  assert.match(backup, /operation: backup/);
  assert.doesNotMatch(
    backup,
    /environment:|configure-aws-credentials|AWS_TOFU|operation: apply/,
  );
  assert.doesNotMatch(apply, /TF_TOKEN_GITHUB|vars\.LATEST_AWS_APPLY_RUN_ID/);
  assert.match(apply, /group: terraform-state-aws\n {2}queue: max/);
  assert.match(plan, /group: terraform-state-aws\n {2}queue: max/);
  assert.equal(
    existsSync(
      new URL('../workflows/aws-terraform-state-backup.yml', import.meta.url),
    ),
    false,
  );
});

test('Apply uses live state and gates actual AWS mutation on an approved saved plan', () => {
  assert.ok(
    applyJob.indexOf('name: Read current AWS state') <
      applyJob.indexOf('configure-aws-credentials'),
  );
  assert.match(applyJob, /run-id: \$\{\{ steps\.state\.outputs\.run-id \}\}/);
  assert.match(applyJob, /-detailed-exitcode -out=tfplan/);
  assert.match(
    applyJob,
    /\[\[ "\$REQUIRE_NO_CHANGES" == true && "\$code" != 0 \]\]/,
  );
  assert.ok(
    applyJob.indexOf('name: Prepare saved AWS Plan') <
      applyJob.indexOf('name: Apply saved AWS Plan'),
  );
  assert.match(applyJob, /tofu apply -input=false -no-color tfplan/);
  assert.match(
    applyJob,
    /contains\(fromJSON\('\["success", "failure"\]'\), steps\.apply\.outcome\)/,
  );
  assert.match(
    applyJob,
    /expected-run-id: \$\{\{ steps\.state\.outputs\.run-id \}\}/,
  );
  assert.match(applyJob, /steps\.publish\.outputs\.published != 'true'/);
  assert.match(
    apply,
    /needs\.apply\.result == 'success' && needs\.apply\.outputs\.state-published == 'true'/,
  );
  assert.match(apply, /inputs: \{ operation: 'backup' \}/);
});

test('no-change verification never terminates a MicroVM', () => {
  const prepare = applyJob.indexOf('name: Prepare saved AWS Plan');
  const cleanup = applyJob.indexOf('name: End the MicroVMs');
  const mutation = applyJob.indexOf('name: Apply saved AWS Plan');
  assert.ok(prepare < cleanup && cleanup < mutation);
  assert.match(applyJob, /if: steps\.plan\.outputs\.has-changes == 'true'/);
  assert.match(applyJob, /\[\[ "\$code" == 2 \]\]/);
  assert.match(applyJob, /TF_VAR_preview_github_client_id:/);
  assert.match(applyJob, /TF_VAR_preview_github_client_secret:/);
  assert.match(applyJob, /name: List the preview links/);
});
