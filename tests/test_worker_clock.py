"""The Worker's clock (scheduled) in the real Worker code: when it starts runs, and when it tells the Owner about problems."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIN, NOW = 60_000, 1_800_000_000_000

HARNESS = r"""
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "fs";
const cases = JSON.parse(readFileSync(process.argv[4], "utf8")), out = [];
const worker = (await import(process.argv[3])).default;
for (const c of cases) {
  const sql = new DatabaseSync(":memory:");
  sql.exec(readFileSync(process.argv[2], "utf8"));
  const D1 = { prepare(q) { const s = { args: [], bind(...a) { s.args = a; return s; },
    first: async (col) => { const r = sql.prepare(q).get(...s.args); return r ? (col ? r[col] : r) : null; },
    run: async () => ({ meta: { changes: Number(sql.prepare(q).run(...s.args).changes) } }),
    all: async () => ({ results: sql.prepare(q).all(...s.args) }) }; return s; },
    batch: async (list) => Promise.all(list.map((s) => s.run())) };
  for (const [k, v] of Object.entries(c.meta)) sql.prepare("INSERT INTO meta (k, v) VALUES (?, ?)").run(k, String(v));
  sql.prepare("INSERT INTO snapshots (key, user_id, updated_at, body) VALUES ('next_due', 0, 0, ?)").run(JSON.stringify(c.next_due));
  for (let i = 0; i < c.pending; i++) sql.prepare("INSERT INTO queue (user_id, kind, payload, created_at) VALUES (1, 'command', '{}', 0)").run();
  let posts = 0; const sent = [];
  globalThis.fetch = async (url, opts = {}) => {
    const u = new URL(String(url));
    if (u.hostname === "api.telegram.org") {
      if (u.pathname.endsWith("/sendMessage")) sent.push(JSON.parse(opts.body).text);
      return Response.json({ ok: true, result: true });
    }
    if (u.pathname.endsWith("/runs")) {  // GitHub's created filter, as ">=<ISO time>"
      const since = Date.parse((u.searchParams.get("created") || ">=1970-01-01T00:00:00Z").slice(2));
      return Response.json({ total_count: c.runs.filter((r) => r.status === u.searchParams.get("status") && r.created >= since).length });
    }
    posts++;
    return new Response(null, { status: c.dispatch_status || 204 });
  };
  Date.now = () => c.now;
  const env = { DB: D1, OWNER_CHAT_ID: "1", TELEGRAM_TOKEN: "123:FAKE", GH_TOKEN: "g", GH_REPO: "x/y", GH_WORKFLOW: "run.yml" };
  await worker.scheduled({ scheduledTime: c.now }, env, { waitUntil() {} });
  out.push({ posts, sent });
}
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Clock(unittest.TestCase):
    def tick(self, **c):
        """One minute of the Worker's clock at NOW (a multiple of 5 minutes): {posts, sent}."""
        c = {"now": NOW, "meta": {}, "next_due": None, "pending": 0, "runs": [], **c}
        with tempfile.TemporaryDirectory() as d:
            Path(d, "h.mjs").write_text(HARNESS, encoding="utf-8")
            Path(d, "w.mjs").write_text((ROOT / "worker" / "src" / "index.js").read_text(encoding="utf-8"), encoding="utf-8")
            Path(d, "cases.json").write_text(json.dumps([c]), encoding="utf-8")
            r = subprocess.run(["node", "h.mjs", str(ROOT / "worker" / "schema.sql"), Path(d, "w.mjs").as_uri(), "cases.json"],
                               cwd=d, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            return json.loads(r.stdout.strip().splitlines()[-1])[0]

    def test_a_run_stuck_in_githubs_queue_does_not_stop_new_ones(self):
        # GitHub left a run "queued" for days: it is never coming, so a due watch still gets its run
        stuck = [{"status": "queued", "created": NOW - 12 * 24 * 60 * MIN}]
        self.assertEqual(self.tick(next_due=NOW - MIN, meta={"last_run_ok": NOW - 20 * MIN}, runs=stuck)["posts"], 1)

    def test_a_run_just_started_is_not_doubled(self):
        fresh = [{"status": "queued", "created": NOW - 2 * MIN}]
        self.assertEqual(self.tick(next_due=NOW - MIN, meta={"last_run_ok": NOW - 20 * MIN}, runs=fresh)["posts"], 0)

    def test_no_watches_no_problem_notices(self):
        dead = {"last_run_ok": NOW - 4 * 60 * MIN}
        self.assertEqual(self.tick(meta=dead)["sent"], [])                         # runs stopped finishing
        self.assertEqual(self.tick(meta=dead, dispatch_status=401)["sent"], [])    # GitHub refuses the token

    def test_problems_are_told_while_someone_needs_the_runs(self):
        dead = {"last_run_ok": NOW - 4 * 60 * MIN}
        self.assertIn("stopped finishing", self.tick(meta=dead, next_due=NOW + 60 * MIN)["sent"][0])  # active watches
        self.assertIn("stopped finishing", self.tick(meta=dead, pending=1)["sent"][-1])               # a command waiting
        refused = self.tick(meta=dead, next_due=NOW - MIN, dispatch_status=401)["sent"]
        self.assertTrue(any("GitHub refused" in t for t in refused))


if __name__ == "__main__":
    unittest.main()
