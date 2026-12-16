import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, realpathSync, rmSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const checkout = process.argv[2];
const archivePath = process.argv[3];
const port = Number(process.argv[4] || 18733);
if (!checkout || !archivePath || !Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error("Usage: node scripts/playnote-qa/start-fixture.mjs <Playnote checkout> <acceptance.zip> [port]");
}

const gameId = "d115f36c-8554-4cdc-89bd-0fc5e356bf62";
const sha = "374305791aa69d440224db738fc024a33da0887023d1181bddebe84f7e24c343";
const archiveOrigin = "https://127.0.0.1:18734";
const zipPath = `/minigame/games/${gameId}/v1/${sha}.zip`;
const checkoutPath = realpathSync(checkout);
const checkoutURL = pathToFileURL(checkoutPath + "/");
const idModule = new URL("packages/domain/src/ids.mjs", checkoutURL).href;

// The Beacon rules and device fixture both pin this game ID.
const hook = registerHooks({
  load(url, context, nextLoad) {
    if (url !== idModule) return nextLoad(url, context);
    return {
      format: "module",
      shortCircuit: true,
      source: `export function createPlaynoteGameId() { return ${JSON.stringify(gameId)}; }`,
    };
  },
});
const { createNativeZipFixture } = await import(
  new URL("scripts/serve-native-zip-fixture.mjs", checkoutURL)
);
hook.deregister();
const { serve } = await import(new URL("node_modules/@hono/node-server/dist/index.mjs", checkoutURL));

const archive = readFileSync(archivePath);
assert.equal(createHash("sha256").update(archive).digest("hex"), sha, "Fixture archive digest changed");
const root = mkdtempSync(join(tmpdir(), "playnote-beacon-fixture-"));
process.on("exit", () => rmSync(root, { recursive: true, force: true }));
const fixture = await createNativeZipFixture(root, { archiveOrigin });
fixture.app.get(zipPath, c => c.body(archive, 200, { "Content-Type": "application/zip" }));
assert.equal((await fixture.saveDraft(archive)).gameId, gameId);

const base = `/game-admin/games/${gameId}`;
const headers = { "x-fixture-actor": "fixture-reviewer", "content-type": "application/json" };
const { data: review } = await fixture.app.request(base + "/native-zip-review", { headers }).then(r => r.json());
assert(review?.approvalDigest, "Fixture review failed");
const publication = await fixture.app.request(base + "/publish", {
  method: "POST", headers, body: JSON.stringify({ nativeZip: review }),
}).then(r => r.json());
assert.equal(publication.code, 0, "Fixture publication failed");
const release = publication.data.nativeZip;
assert.equal(release.gameId, gameId);
assert.equal(release.releaseVersion, 1);
assert.equal(release.archiveSHA256, sha);
assert.equal(release.gamePackageUrl, archiveOrigin + zipPath);

const server = serve({ fetch: fixture.app.fetch, hostname: "127.0.0.1", port }, () => {
  console.log(`Playnote QA fixture listening on 127.0.0.1:${port}`);
});
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => server.close(() => process.exit(0)));
}
