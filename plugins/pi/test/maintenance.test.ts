import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { Maintenance } from "../maintenance.ts";

class FakeChild extends EventEmitter {
  unref(): this {
    return this;
  }
}

const scope = { root: "/tmp/memsearch-test", collection: "ms_test", memoryDir: "/tmp/memsearch-test/.memsearch/memory" };

test("maintenance coalesces wake calls during the TS cooldown and keeps a trailing wake", async () => {
  const children: FakeChild[] = [];
  const maintenance = new Maintenance(
    scope,
    "/tmp/plugin",
    undefined,
    () => 0,
    () => {
      const child = new FakeChild();
      children.push(child);
      return child;
    },
    10,
  );

  maintenance.wake();
  maintenance.wake();
  assert.equal(children.length, 1);

  children[0].emit("exit");
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(children.length, 2);

  children[1].emit("exit");
});

test("maintenance does not spawn another runner while one is active", () => {
  const child = new FakeChild();
  let spawned = 0;
  const maintenance = new Maintenance(
    scope,
    "/tmp/plugin",
    undefined,
    () => 0,
    () => {
      spawned += 1;
      return child;
    },
    0,
  );

  maintenance.wake();
  maintenance.wake();
  assert.equal(spawned, 1);
  child.emit("exit");
});

test("a failed spawn that emits error and exit does not spawn twice", () => {
  const children: FakeChild[] = [];
  const maintenance = new Maintenance(
    scope,
    "/tmp/plugin",
    undefined,
    () => 0,
    () => {
      const child = new FakeChild();
      children.push(child);
      return child;
    },
    0,
  );

  maintenance.wake();
  // A note arrives while the pass is running, so one trailing wake is owed.
  maintenance.wake();
  assert.equal(children.length, 1);

  children[0].emit("error", new Error("spawn python ENOENT"));
  children[0].emit("exit");
  // The trailing wake spawned the second runner exactly once.
  assert.equal(children.length, 2);

  children[1].emit("exit");
  assert.equal(children.length, 2);
});

test("a throwing spawn keeps the pending wake for the next attempt", () => {
  const children: FakeChild[] = [];
  let calls = 0;
  const maintenance = new Maintenance(
    scope,
    "/tmp/plugin",
    undefined,
    () => 0,
    () => {
      calls += 1;
      if (calls === 2) throw new Error("python went away");
      const child = new FakeChild();
      children.push(child);
      return child;
    },
    0,
  );

  maintenance.wake();
  maintenance.wake();
  children[0].emit("exit");
  // The retry threw, so nothing was spawned and the request stays queued.
  assert.equal(children.length, 1);

  maintenance.wake();
  assert.equal(children.length, 2);
  children[1].emit("exit");
});
