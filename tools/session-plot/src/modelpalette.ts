export type ModelProvider = "anthropic" | "openai";
export type PriceTier = "cool" | "low-mid" | "mid" | "warm" | "hottest";

const PALETTE: Record<ModelProvider, Record<PriceTier, string>> = {
  anthropic: { cool: "--model-anthropic-cool", "low-mid": "--model-anthropic-low-mid", mid: "--model-anthropic-mid", warm: "--model-anthropic-warm", hottest: "--model-anthropic-hottest" },
  openai: { cool: "--model-openai-cool", "low-mid": "--model-openai-low-mid", mid: "--model-openai-mid", warm: "--model-openai-warm", hottest: "--model-openai-hottest" },
};

function tierForRate(outputRate: number): PriceTier {
  if (outputRate < 5) return "cool";
  if (outputRate < 10) return "low-mid";
  if (outputRate <= 15) return "mid";
  if (outputRate < 40) return "warm";
  return "hottest";
}

// Price-based colors use only the base output rate, never a turn's spend or mode.
export function modelPaletteToken(provider: ModelProvider, outputRate: number): string {
  return PALETTE[provider][tierForRate(outputRate)];
}

// Known legacy Claude family names remain identifiable when older local pricing lacks a rate.
export function legacyClaudeTier(model: string): PriceTier | null {
  if (!model.toLowerCase().startsWith("claude-")) return null;
  const name = model.toLowerCase();
  if (name.includes("haiku")) return "cool";
  if (name.includes("sonnet")) return "mid";
  if (name.includes("opus")) return "warm";
  if (name.includes("fable")) return "hottest";
  return null;
}

export function modelProvider(model: string): ModelProvider | null {
  if (/^claude-/i.test(model)) return "anthropic";
  if (/^gpt-/i.test(model)) return "openai";
  return null;
}

export function modelPaletteTokenForTier(provider: ModelProvider, tier: PriceTier): string {
  return PALETTE[provider][tier];
}
