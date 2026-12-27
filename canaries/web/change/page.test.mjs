import assert from "node:assert/strict";
import { test } from "node:test";
import { page } from "./page.mjs";

test("shows an empty state", () => assert.match(page([]), /No notes yet/));
test("escapes notes", () => assert.ok(!page(["<b>"]).includes("<b>")));
test("shows how many notes there are", () => {
  assert.match(page([]), /Notes \(0\)/);
  assert.match(page(["a", "b"]), /Notes \(2\)/);
});
