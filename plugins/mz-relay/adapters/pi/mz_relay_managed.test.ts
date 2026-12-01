import assert from "node:assert/strict";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { FAKE_TOKEN, FakeRelayd } from "../testing/fake_relayd.ts";
import { FakePi, piMessage } from "../testing/fake_pi.ts";
import { TEST_TIMEOUT } from "../testing/rig.ts";
import { exchange, TempHome, waitUntil } from "../testing/support.ts";
import mzRelay from "./mz_relay.ts";

const worker = "mzr-fixture";
const attempt = "01JC0000000000000000000001";
const credential = "test-attempt-credential";
const probePrompt = "Call the relay peers tool.";

test("managed Pi keeps native delivery and reconnects without registering direct tools", TEST_TIMEOUT, async () => {
  const home = new TempHome();
  const auth = join(home.root, "attempt.auth");
  const spawnLog = join(home.root, "spawn.env");
  const bin = join(home.root, "daemon");
  writeFileSync(auth, JSON.stringify({ worker_id: worker, attempt_id: attempt, credential }), { mode: 0o600 });
  writeFileSync(bin, `#!/bin/sh\nenv > '${spawnLog}'\n`, { mode: 0o700 });
  home.writeInstallRecord({ bin });
  const env = {
    MZ_RELAY_NAME: worker,
    MZ_RELAY_MANAGED_AUTH_FILE: auth,
    MZ_RELAY_ORCHESTRATOR_AUTH_FILE: "/test/controller.auth",
    MZ_RELAY_PI_PROBE_PROMPT: probePrompt,
    MZ_RELAY_RECONNECT_MS: "20",
    XDG_RUNTIME_DIR: home.root,
  };
  home.applyEnv(env);
  const pi = new FakePi();
  let relayd: FakeRelayd | undefined;
  try {
    mzRelay(pi);
    assert.deepEqual(pi.tools, []);
    await pi.sessionStart();
    await waitUntil(() => existsSync(spawnLog), "detached daemon environment");
    const childEnv = readFileSync(spawnLog, "utf8");
    for (const key of ["MZ_RELAY_MANAGED_AUTH_FILE", "MZ_RELAY_ORCHESTRATOR_AUTH_FILE"]) {
      assert.doesNotMatch(childEnv, new RegExp(`^${key}=`, "m"));
    }
    assert.ok(childEnv.includes(`MZ_RELAY_HOME=${home.home}\n`));
    assert.ok(childEnv.includes(`XDG_RUNTIME_DIR=${home.root}\n`));

    relayd = new FakeRelayd(home.run);
    relayd.onOp("register", () => ({
      result: {
        token: FAKE_TOKEN,
        brief: "Managed Pi worker",
        ext_tools: [{ name: "board_view", description: "View board", inputSchema: { type: "object" } }],
      },
    }));
    await relayd.listen();
    const first = await relayd.waitFor("register");
    assert.equal(first.args.managed_attempt, attempt);
    assert.equal(first.args.managed_credential, credential);
    assert.equal(first.args.name, worker);
    assert.deepEqual(first.args.delivery, { socket: home.adapterSocket("pi"), pid: process.pid });
    assert.deepEqual(pi.tools, []);

    await pi.beforeAgentStart({ messageType: "user", prompt: probePrompt });
    assert.equal((await pi.toolCall("write"))?.block, true);
    assert.equal(await pi.toolCall("mcp__relay__peers"), undefined);
    await pi.fire("agent_settled");
    assert.equal(await pi.toolCall("write"), undefined);

    const response = await exchange(home.adapterSocket("pi"), {
      op: "deliver", id: "managed-1", text: "managed delivery", gate: "read_only",
    });
    assert.deepEqual(response, { ack: "managed-1", state: "handed_off" });
    assert.equal(pi.sent[0]?.msg.content, "managed delivery");
    await pi.context([piMessage.peer("managed-1", "read_only")]);
    assert.equal(await pi.toolCall("mcp__relay__peers"), undefined);
    assert.equal((await pi.toolCall("bash"))?.block, true);

    // A reconnect must remain bound to the original attempt even if the handoff changes.
    writeFileSync(auth, JSON.stringify({ worker_id: worker, attempt_id: attempt, credential: "replacement" }));
    relayd.dropConnection(first.conn);
    const second = await relayd.waitFor("register", 3000, (frame) => frame.conn !== first.conn);
    assert.deepEqual(second.args, first.args);
    assert.deepEqual(pi.tools, []);
    assert.ok(!home.readLog("pi").includes(credential));
  } finally {
    await pi.sessionShutdown();
    await relayd?.close();
    home.dispose();
  }
});
