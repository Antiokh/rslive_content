"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workflow = fs.readFileSync(
  path.join(__dirname, "../workflows/humanizer-russian-review.yml"), "utf8"
);
const dispatcher = fs.readFileSync(
  path.join(__dirname, "../workflows/humanizer-base-refresh.yml"), "utf8"
);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

function extract(file, name) {
  const lines = file.split("\n");
  const start = lines.findIndex(line => line.includes("- name: " + name));
  const script = lines.findIndex((line, i) => i > start && line === "          script: |");
  assert.ok(start >= 0 && script > start, "Missing workflow script: " + name);
  const end = lines.findIndex((line, i) => i > script && line.startsWith("      - name: "));
  return lines.slice(script + 1, end < 0 ? undefined : end)
    .map(line => line.startsWith("            ") ? line.slice(12) : line)
    .join("\n");
}

assert.ok(workflow.includes("workflow_dispatch:"));
assert.ok(workflow.includes("cancel-in-progress: true"));
assert.ok(workflow.includes("steps.pr.outputs.base_sha"));
assert.ok(workflow.includes("steps.pr.outputs.head_sha"));
assert.ok(workflow.includes("steps.finalize.outcome == 'success'"));
assert.ok(workflow.includes("--inline-output"));
assert.ok(dispatcher.includes("branches: [main]"));
assert.ok(dispatcher.includes("actions: write"));

const publish = new AsyncFunction("github", "context", "core", "process", "require",
  extract(workflow, "Комментарий и замечания в diff"));
const resolve = new AsyncFunction("github", "context", "core", "process",
  extract(workflow, "Получение текущих refs PR"));
const refresh = new AsyncFunction("github", "context", "core", "setTimeout",
  extract(dispatcher, "Повторная проверка открытых PR к main"));
const lookupFailure = new AsyncFunction("github", "context", "core", "process",
  extract(workflow, "Уведомление при недоступности исходного PR"));

const expected = {
  head: { sha: "a".repeat(40) },
  base: { ref: "main", sha: "b".repeat(40) },
};
const pr = {
  state: "open", head: { ...expected.head, repo: { full_name: "Antiokh/rslive_content" } },
  base: expected.base, user: { login: "author" },
};

(async () => {
  async function resolvePr(prData, eventName = "workflow_dispatch", baseTip = expected.base.sha) {
    const outputs = {};
    await resolve(
      { rest: { pulls: { get: async () => ({ data: prData }) },
        git: { getRef: async args => {
          assert.equal(args.ref, "heads/" + prData.base.ref);
          return {data: {object: {sha: baseTip}}};
        } } } },
      { eventName, repo: { owner: "Antiokh", repo: "rslive_content" } },
      { setOutput: (k, v) => { outputs[k] = v; }, info: () => {} },
      { env: { REVIEW_PR_NUMBER: "7" } },
    );
    return outputs;
  }

  assert.equal((await resolvePr(pr)).active, "true");
  assert.deepEqual(JSON.parse((await resolvePr(pr)).target), expected);
  const staleBaseMetadata = {...pr, base: {...pr.base, sha: "c".repeat(40)}};
  const fresh = await resolvePr(staleBaseMetadata);
  assert.equal(fresh.base_sha, expected.base.sha);
  assert.deepEqual(JSON.parse(fresh.target), expected);
  for (const excluded of [
    { ...pr, state: "closed" },
    { ...pr, base: { ...pr.base, ref: "release" } },
    { ...pr, head: { ...pr.head, repo: { full_name: "other/fork" } } },
    { ...pr, user: { login: "dependabot[bot]" } },
  ]) assert.equal((await resolvePr(excluded)).active, "false");
  assert.equal((await resolvePr(pr, "pull_request")).active, "true");

  const seenDispatch = [];
  await refresh({
    paginate: async () => [
      { number: 7, ...pr },
      { number: 8, ...pr, base: { ref: "release", sha: pr.base.sha } },
      { number: 9, ...pr, head: { ...pr.head, repo: { full_name: "fork/pr" } } },
    ],
    rest: {
      pulls: { list: async () => {} },
      actions: { createWorkflowDispatch: async args => seenDispatch.push(args) },
    },
  }, { repo: { owner: "Antiokh", repo: "rslive_content" } }, { info: () => {} });
  assert.deepEqual(seenDispatch.map(x => x.inputs.pr_number), ["7"]);
  assert.equal(seenDispatch[0].workflow_id, "humanizer-russian-review.yml");

  // One rejected dispatch must not suppress all later PRs.
  const attempted = [], warnings = [], failures = [];
  await refresh({
    paginate: async () => [
      { number: 10, ...pr },
      { number: 11, ...pr },
    ],
    rest: {
      pulls: { list: async () => {} },
      actions: { createWorkflowDispatch: async args => {
        attempted.push(args.inputs.pr_number);
        if (args.inputs.pr_number === "10") {
          const error = new Error("API refused dispatch");
          error.status = 422;
          throw error;
        }
      } },
    },
  }, { repo: { owner: "Antiokh", repo: "rslive_content" } },
  { info: () => {}, warning: msg => warnings.push(msg),
    setFailed: msg => failures.push(msg) });
  assert.deepEqual(attempted, ["10", "11"]);
  assert.ok(warnings.some(x => x.includes("10")));
  assert.ok(failures.some(x => x.includes("10")));

  const retryDelays = [], throttleAttempts = [];
  await refresh({
    paginate: async () => [{number: 7, ...pr}, {number: 8, ...pr}],
    rest: { pulls: { list: async () => {} }, actions: {
      createWorkflowDispatch: async args => {
        throttleAttempts.push(args.inputs.pr_number);
        if (throttleAttempts.length === 1) {
          const error = new Error("Secondary rate limit");
          error.status = 403;
          error.response = { headers: {"retry-after": "30"} };
          throw error;
        }
      },
    } },
  }, { repo: { owner: "Antiokh", repo: "rslive_content" } },
  { info: () => {}, warning: () => {}, setFailed: msg => { throw new Error(msg); } },
  (callback, ms) => { retryDelays.push(ms); callback(); });
  assert.deepEqual(throttleAttempts, ["7", "7", "8"]);
  assert.deepEqual(retryDelays, [30000]);

  // If the initial API lookup fails, invalidate a bot-owned summary only,
  // using the GitHub pull_request event identity (no unconfirmed SHA).
  const failureWrites = [];
  const failureGithub = {
    rest: { issues: {
      listComments: async () => {},
      updateComment: async args => failureWrites.push({ kind: "update", args }),
      createComment: async args => failureWrites.push({ kind: "comment", args }),
    } },
    paginate: async () => [
      { id: 42, user: { login: "github-actions[bot]" },
        body: "<!-- humanizer-russian-review -->" },
    ],
  };
  await lookupFailure(failureGithub,
    { repo: { owner: "Antiokh", repo: "rslive_content" },
      payload: { pull_request: { number: 7 } } },
    { info: () => {} });
  assert.equal(failureWrites[0].kind, "update");
  assert.ok(failureWrites[0].args.body.includes("Прежний отчёт не подтверждает"));

  // A manually dispatched run cannot establish refs on an API failure.
  // It may invalidate an existing bot-owned summary, not create a new one.
  const dispatchedContext = { eventName: "workflow_dispatch",
    repo: { owner: "Antiokh", repo: "rslive_content" } };
  const reservedLedger = "<!-- humanizer-inline-ledger:v1 8 " + "a".repeat(20) + " -->";
  failureGithub.paginate = async () => [{
    id: 42, user: { login: "github-actions[bot]" },
    body: "<!-- humanizer-russian-review -->\n" + reservedLedger,
  }];
  await lookupFailure(failureGithub, dispatchedContext, {},
    { env: { REVIEW_PR_NUMBER: "7" } });
  assert.equal(failureWrites.at(-1).kind, "update");
  assert.ok(failureWrites.at(-1).args.body.includes(reservedLedger));
  const before = failureWrites.length;
  failureGithub.paginate = async () => [];
  await lookupFailure(failureGithub, dispatchedContext, {},
    { env: { REVIEW_PR_NUMBER: "7" } });
  assert.equal(failureWrites.length, before);


  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "rslive-humanizer-"));
  const commentFile = path.join(temp, "comment.md");
  const inlineFile = path.join(temp, "inline.json");
  const id = "a".repeat(20);
  fs.writeFileSync(commentFile, "<!-- humanizer-russian-review -->\nТестовый отчёт\n");
  fs.writeFileSync(inlineFile, JSON.stringify([{
    path: "src/content/docs/example.mdx", line: 2, id,
    body: "**Замечание**\n\nФрагмент\n\n<!-- humanizer-inline:" + id + " -->",
  }]));
  const defaultNotes = JSON.parse(fs.readFileSync(inlineFile, "utf8"));

  async function run({ current = pr, comments = [], oldInline = [],
                       patch = "@@ -1 +1,2 @@\n context\n+новая строка",
                       changedAfter = null, notes = defaultNotes, lookupFailsAt = null,
                       tipChangesAt = null, newerSummary = false, postFails = false } = {}) {
    fs.writeFileSync(inlineFile, JSON.stringify(notes));
    const writes = [];
    let reads = 0;
    let tipReads = 0;
    let liveBody = null;
    const github = {
      rest: {
        pulls: {
          get: async () => {
            const call = reads++;
            if (lookupFailsAt === call) throw Object.assign(new Error("Lookup failed"), { status: 404 });
            return { data: changedAfter && call >= 1 ? changedAfter : current };
          },
          listFiles: async () => {},
          listReviewComments: async () => {},
          createReview: async args => {
            writes.push({ kind: "review", args });
            if (postFails) throw new Error("Ambiguous POST outcome");
          },
        },
        git: { getRef: async args => {
          assert.equal(args.ref, "heads/main");
          return {data: {object: {sha: tipChangesAt !== null && tipReads++ >= tipChangesAt
            ? "c".repeat(40) : expected.base.sha}}};
        }},
        issues: {
          listComments: async () => {},
          getComment: async () => ({data: { user: {login: "github-actions[bot]"},
            body: newerSummary ? "newer run report" : liveBody }}),
          createComment: async args => {
            liveBody = args.body; writes.push({ kind: "comment", args });
            return { data: {id: 12} };
          },
          updateComment: async args => {
            liveBody = args.body; writes.push({ kind: "update", args });
          },
        },
      },
      paginate: async fn => {
        if (fn === github.rest.issues.listComments) return comments;
        if (fn === github.rest.pulls.listReviewComments) return oldInline;
        if (fn === github.rest.pulls.listFiles) return [{
          filename: "src/content/docs/example.mdx", status: "modified", patch,
        }];
        throw new Error("Unexpected pagination");
      },
    };
    await publish(github,
      { repo: { owner: "Antiokh", repo: "rslive_content" } },
      { info: () => {}, warning: msg => writes.push({ kind: "warning", msg }),
        setFailed: msg => writes.push({ kind: "failed", msg }) },
      { env: {
        COMMENT_PATH: commentFile, INLINE_PATH: inlineFile,
        REVIEW_PR_NUMBER: "7", REVIEW_TARGET: JSON.stringify(expected),
      } }, require);
    return writes;
  }
  try {
    const normal = await run();
    assert.deepEqual(normal.map(x => x.kind), ["comment", "review"]);
    assert.equal(normal[1].args.comments[0].line, 2);
    assert.equal(normal[1].args.comments[0].side, "RIGHT");
    assert.equal((await run({ patch: "@@ -1,2 +1,2 @@\n unchanged\n+line other" }))
      .filter(x => x.kind === "review").length, 1); // same added line
    assert.equal((await run({ patch: "@@ -1,2 +1,2 @@\n+another\n unchanged" }))
      .filter(x => x.kind === "review").length, 0); // line 2 context
    assert.deepEqual((await run({ oldInline: [{
      user: { login: "github-actions[bot]" },
      body: "<!-- humanizer-inline:" + id + " -->",
    }] })).map(x => x.kind), ["comment"]);
    assert.deepEqual((await run({ current: { ...pr, state: "closed" } })).map(x => x.kind), []);
    assert.deepEqual((await run({ changedAfter: {
      ...pr, base: { ...pr.base, ref: "other" },
    } })).map(x => x.kind), []);
    assert.deepEqual((await run({ current: staleBaseMetadata })).map(x => x.kind), ["comment", "review"]);
    assert.deepEqual((await run({ tipChangesAt: 1 })).map(x => x.kind), []);
    // A contributor cannot spoof ownership by pasting the hidden summary marker.
    assert.deepEqual((await run({ comments: [{
      id: 10, user: { login: "contributor" },
      body: "<!-- humanizer-russian-review -->",
    }] })).map(x => x.kind), ["comment", "review"]);
    assert.deepEqual((await run({ comments: [{
      id: 12, user: { login: "github-actions[bot]" },
      body: "<!-- humanizer-russian-review -->",
    }] })).map(x => x.kind), ["update", "review"]);
    const existingSummary = { id: 12, user: { login: "github-actions[bot]" },
      body: "<!-- humanizer-russian-review -->" };
    for (const lookupFailsAt of [0, 1, 2]) {
      const failed = await run({ comments: [existingSummary], lookupFailsAt });
      assert.ok(failed.some(x => x.kind === "failed"));
      assert.ok(failed.filter(x => x.kind === "update").at(-1).args.body.includes("не удалось подтвердить"));
      assert.ok(!failed.some(x => x.kind === "review"));
      const saved = failed.filter(x => x.kind === "update").at(-1).args.body;
      assert.match(saved, /humanizer-inline-ledger:v1 0  -->/);
      const retry = await run({ comments: [{ ...existingSummary, body: saved }] });
      assert.ok(retry.some(x => x.kind === "review"));
    }
    const movedAfterReservation = await run({ comments: [existingSummary], tipChangesAt: 2 });
    assert.deepEqual(movedAfterReservation.map(x => x.kind), ["update", "update"]);
    assert.match(movedAfterReservation.at(-1).args.body, /humanizer-inline-ledger:v1 0  -->/);
    const newer = await run({comments: [existingSummary], tipChangesAt: 2, newerSummary: true});
    assert.deepEqual(newer.map(x => x.kind), ["update"]);
    const uncertain = await run({comments: [existingSummary], postFails: true});
    assert.deepEqual(uncertain.map(x => x.kind), ["update", "review", "warning"]);
    assert.match(uncertain[0].args.body, /humanizer-inline-ledger:v1 1 /);
    const quotedId = await run({ oldInline: [{
      user: { login: "github-actions[bot]" },
      body: "> Ложный маркер humanizer-inline:" + id + " здесь лишь цитируется.",
    }]});
    assert.ok(quotedId.some(x => x.kind === "review"));
    const groupNew = await run({ oldInline: [{
      user: { login: "github-actions[bot]" },
      body: "<!-- humanizer-inline:" + id + " -->",
    }], notes: [defaultNotes[0], {...defaultNotes[0], id: "b".repeat(20), body: "Новое"}] });
    const newBody = groupNew.find(x => x.kind === "review").args.comments[0].body;
    assert.ok(newBody.includes("Новое"));
    assert.ok(!newBody.includes(id));


    // Source lines beginning "++" arrive as "+++" in Git's hunk; counting
    // them is necessary to anchor subsequent lines correctly.
    const plusLine = await run({
      notes: [{ ...defaultNotes[0], line: 3 }],
      patch: "@@ -0,0 +1,3 @@\n+first\n+++literal plus\n+target",
    });
    assert.equal(plusLine.filter(x => x.kind === "review").length, 1);
    assert.equal(plusLine.find(x => x.kind === "review").args.comments[0].line, 3);

    // Eight groups is a lifetime cap for this PR, not eight per refresh.
    const manyNotes = Array.from({ length: 12 }, (_, i) => ({
      ...defaultNotes[0],
      line: i + 1,
      id: i.toString(16).padStart(20, "0"),
      body: "<!-- humanizer-inline:" + i.toString(16).padStart(20, "0") + " -->",
    }));
    const manyPatch = "@@ -0,0 +1,12 @@\n" +
      Array.from({ length: 12 }, (_, i) => "+line " + (i + 1)).join("\n");
    const firstBatch = await run({ notes: manyNotes, patch: manyPatch });
    const firstReview = firstBatch.find(x => x.kind === "review");
    assert.equal(firstReview.args.comments.length, 8);
    const alreadyPublished = firstReview.args.comments.map(comment => ({
      user: { login: "github-actions[bot]" }, body: comment.body,
    }));
    assert.equal((await run({ notes: manyNotes, patch: manyPatch,
      oldInline: alreadyPublished })).filter(x => x.kind === "review").length, 0);
    const followUp = await run({ notes: manyNotes, patch: manyPatch,
      oldInline: alreadyPublished.slice(0, 2) });
    assert.equal(followUp.find(x => x.kind === "review").args.comments.length, 6);
    // A deleted inline comment does not refund a reserved slot; the summary
    // ledger is written before createReview and is independent of deletions.
    const savedSummary = firstBatch.find(x => x.kind === "comment").args.body;
    assert.match(savedSummary, /humanizer-inline-ledger:v1 8 /);
    const afterDeletion = await run({ notes: manyNotes, patch: manyPatch,
      comments: [{ ...existingSummary, body: savedSummary }],
      oldInline: alreadyPublished.slice(0, 2) });
    assert.deepEqual(afterDeletion.map(x => x.kind), ["update"]);
    assert.match(afterDeletion[0].args.body, /humanizer-inline-ledger:v1 8 /);


    console.log("Humanizer inline publication, ref checks, spoofing and dispatch: OK");
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
