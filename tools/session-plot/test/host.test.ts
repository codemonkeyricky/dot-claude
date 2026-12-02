import { test } from "node:test";
import assert from "node:assert/strict";
import { isAllowedHost, lanNames } from "../src/host";

test("accepts the three loopback forms with the right port", () => {
  assert.equal(isAllowedHost("127.0.0.1:4395", 4395), true);
  assert.equal(isAllowedHost("localhost:4395", 4395), true);
  assert.equal(isAllowedHost("[::1]:4395", 4395), true);
});

test("host matching is case-insensitive", () => {
  assert.equal(isAllowedHost("LOCALHOST:4395", 4395), true);
  assert.equal(isAllowedHost("Localhost:4395", 4395), true);
});

test("rejects the wrong port", () => {
  assert.equal(isAllowedHost("127.0.0.1:4396", 4395), false);
  assert.equal(isAllowedHost("localhost:80", 4395), false);
  assert.equal(isAllowedHost("[::1]:4396", 4395), false);
});

test("rejects other hosts, including a DNS-rebinding style name", () => {
  assert.equal(isAllowedHost("evil.example:4395", 4395), false);
  assert.equal(isAllowedHost("127.0.0.1.evil.example:4395", 4395), false);
  assert.equal(isAllowedHost("0.0.0.0:4395", 4395), false);
});

test("rejects a missing host header and a host without a port", () => {
  assert.equal(isAllowedHost(undefined, 4395), false);
  assert.equal(isAllowedHost("", 4395), false);
  assert.equal(isAllowedHost("127.0.0.1", 4395), false);
  assert.equal(isAllowedHost("[::1]", 4395), false);
});

test("extra hostname is accepted bare and with the right port", () => {
  assert.equal(isAllowedHost("mybox", 4395, ["mybox"]), true);
  assert.equal(isAllowedHost("mybox:4395", 4395, ["mybox"]), true);
});

test("extra LAN IP is accepted bare and with the right port", () => {
  assert.equal(isAllowedHost("192.168.1.20", 4395, ["192.168.1.20"]), true);
  assert.equal(isAllowedHost("192.168.1.20:4395", 4395, ["192.168.1.20"]), true);
});

test("an unknown host is rejected even when extra names are given", () => {
  assert.equal(isAllowedHost("evil.example", 4395, ["mybox", "192.168.1.20"]), false);
  assert.equal(isAllowedHost("evil.example:4395", 4395, ["mybox", "192.168.1.20"]), false);
});

test("a listed name with the wrong port is rejected", () => {
  assert.equal(isAllowedHost("mybox:4396", 4395, ["mybox"]), false);
  assert.equal(isAllowedHost("192.168.1.20:80", 4395, ["192.168.1.20"]), false);
});

test("an undefined host is rejected even when extra names are given", () => {
  assert.equal(isAllowedHost(undefined, 4395, ["mybox"]), false);
});

test("with no extra names a LAN IP is rejected and loopback behaviour is unchanged", () => {
  assert.equal(isAllowedHost("192.168.1.20", 4395), false);
  assert.equal(isAllowedHost("192.168.1.20:4395", 4395), false);
  assert.equal(isAllowedHost("127.0.0.1:4395", 4395, []), true);
  assert.equal(isAllowedHost("localhost", 4395), false);
});

test("extra names are matched case-insensitively", () => {
  assert.equal(isAllowedHost("MyBox:4395", 4395, ["mybox"]), true);
  assert.equal(isAllowedHost("MYBOX", 4395, ["MyBox"]), true);
});

test("a bare name with no port is never accepted for loopback", () => {
  assert.equal(isAllowedHost("127.0.0.1", 4395), false);
  assert.equal(isAllowedHost("localhost", 4395, ["mybox"]), false);
});

test("lanNames returns non-empty strings with no loopback 127.0.0.1 entry", () => {
  const names = lanNames();
  assert.ok(Array.isArray(names));
  for (const n of names) {
    assert.equal(typeof n, "string");
    assert.ok(n.length > 0);
  }
  assert.equal(names.includes("127.0.0.1"), false);
  assert.equal(new Set(names).size, names.length);
});
