import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { type OcPlugin, OcRig } from "../testing/fake_opencode.ts";
import { TEST_TIMEOUT, useRig } from "../testing/rig.ts";
import { waitUntil } from "../testing/support.ts";
import { MzRelayPlugin } from "./mz_relay.ts";

const startRig = useRig((options) => OcRig.start(MzRelayPlugin as unknown as OcPlugin, options));

test("direct daemon spawn retains relay paths and reconnects without capabilities", TEST_TIMEOUT, async () => {
  const rig = await startRig({
    relayd: false,
    recordingBin: "install.json",
    setup: () => ({
      MZ_RELAY_MANAGED_AUTH_FILE: "/private/attempt",
      MZ_RELAY_ORCHESTRATOR_AUTH_FILE: "/private/operator",
      MZ_RELAY_PYTHON: "/trusted/python",
      PROVIDER_API_KEY: "provider-secret",
    }),
  });
  const record = JSON.parse(readFileSync(join(rig.home.home, "install.json"), "utf8")) as { bin: string };
  writeFileSync(record.bin, [
    "#!/bin/sh",
    '{',
    'printf "%s\\n" "MZ_RELAY_HOME=$MZ_RELAY_HOME" "MZ_RELAY_PYTHON=$MZ_RELAY_PYTHON" "PATH_PRESENT=${PATH+x}"',
    'printf "%s\\n" "MANAGED=${MZ_RELAY_MANAGED_AUTH_FILE+x}" "OPERATOR=${MZ_RELAY_ORCHESTRATOR_AUTH_FILE+x}" "PROVIDER=${PROVIDER_API_KEY+x}"',
    '} > "$MZ_RELAY_HOME/child.env"',
    '',
  ].join("\n"));
  await rig.chat("s1");
  const output = join(rig.home.home, "child.env");
  let child = "";
  await waitUntil(() => {
    try {
      child = readFileSync(output, "utf8");
      return child.includes("PROVIDER=");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return false;
      throw error;
    }
  }, "daemon environment");
  assert.ok(child.includes(`MZ_RELAY_HOME=${rig.home.home}\n`));
  assert.ok(child.includes("MZ_RELAY_PYTHON=/trusted/python\n"));
  assert.match(child, /^PATH_PRESENT=x$/m);
  assert.doesNotMatch(child, /^(MANAGED|OPERATOR|PROVIDER)=x$/m);
  await (await rig.startRelayd()).waitFor("register");
});
