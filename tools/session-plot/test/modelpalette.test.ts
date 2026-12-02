import { test } from "node:test";
import assert from "node:assert/strict";
import { modelPaletteToken, modelPaletteTokenForTier, legacyClaudeTier, modelProvider } from "../src/modelpalette";
import { priceFor } from "../src/cost";

test("output-rate tier boundaries are stable and inclusive as specified", () => {
  const token = (rate: number) => modelPaletteToken("anthropic", rate);
  assert.equal(token(4.99), "--model-anthropic-cool");
  assert.equal(token(5), "--model-anthropic-low-mid");
  assert.equal(token(9.99), "--model-anthropic-low-mid");
  assert.equal(token(10), "--model-anthropic-mid");
  assert.equal(token(15), "--model-anthropic-mid");
  assert.equal(token(15.01), "--model-anthropic-warm");
  assert.equal(token(39.99), "--model-anthropic-warm");
  assert.equal(token(40), "--model-anthropic-hottest");
});

test("provider shades distinguish providers while matching tiers share a hue role", () => {
  for (const tier of ["cool", "low-mid", "mid", "warm", "hottest"] as const) {
    assert.notEqual(modelPaletteTokenForTier("anthropic", tier), modelPaletteTokenForTier("openai", tier));
    assert.equal(modelPaletteTokenForTier("anthropic", tier), `--model-anthropic-${tier}`);
  }
});

test("provider detection is strict and legacy Claude families retain their intended tiers", () => {
  assert.equal(modelProvider("claude-sonnet-4-20250514"), "anthropic");
  assert.equal(modelProvider("gpt-6.2-sol[1m]"), "openai");
  assert.equal(modelProvider("gpt-5.6-sol"), "openai");
  assert.equal(modelProvider("not-a-gpt-6.2-sol"), null);
  assert.equal(modelProvider("unknown-model"), null);
  assert.equal(legacyClaudeTier("claude-haiku-4-5"), "cool");
  assert.equal(legacyClaudeTier("claude-sonnet-4-5"), "mid");
  assert.equal(legacyClaudeTier("claude-opus-4-1"), "warm");
  assert.equal(legacyClaudeTier("claude-fable-1"), "hottest");
  assert.equal(legacyClaudeTier("claude-unknown"), null);
  assert.equal(legacyClaudeTier("random-haiku"), null);
});

test("available canonical rates resolve through stable dated lookup", () => {
  const sonnet = priceFor("claude-sonnet-5-5");
  const fable = priceFor("claude-fable-5-2");
  const sol = priceFor("gpt-6.2-sol");
  const astra = priceFor("gpt-6.2-astra");
  const luna = priceFor("gpt-6-luna");
  const terra = priceFor("gpt-6.1-terra");
  const solOneMillion = priceFor("gpt-6.2-sol[1m]");
  const gptFive = priceFor("gpt-5.6-sol");
  const datedClaude = priceFor("claude-sonnet-5-5-20261103");
  assert.ok(sonnet && fable && sol && astra && luna && terra && solOneMillion && gptFive && datedClaude);
  assert.equal(modelPaletteToken("anthropic", sonnet.out), "--model-anthropic-mid");
  assert.equal(modelPaletteToken("anthropic", fable.out), "--model-anthropic-hottest");
  assert.equal(modelPaletteToken("openai", sol.out), "--model-openai-mid");
  assert.equal(modelPaletteToken("openai", terra.out), "--model-openai-low-mid");
  assert.equal(modelPaletteToken("openai", astra.out), "--model-openai-hottest");
  assert.equal(modelPaletteToken("openai", luna.out), "--model-openai-cool");
  assert.equal(modelPaletteToken("openai", solOneMillion.out), "--model-openai-mid");
  assert.equal(modelPaletteToken("openai", gptFive.out), "--model-openai-warm");
  assert.equal(modelPaletteToken("anthropic", datedClaude.out), "--model-anthropic-mid");
});
