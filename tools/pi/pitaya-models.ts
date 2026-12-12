// Registers the `pitaya` provider with every model llm-proxy lists on
// /v1/models, so a model added to koi (or to llm-proxy's local_models, like
// Spark and Qwen4) is selectable in /model without editing models.json.
//
// The list comes from llm-proxy, not koi's llama.cpp router: the router lists
// only its own presets, while llm-proxy adds the models it routes elsewhere,
// with the context size each server really allocates (`context_length`).
//
// The last good list is kept in ~/.cache/pi/pitaya-models.json, so pi still
// offers it when offline or signed out; with neither, only the configured
// default model is there. shared/programs/pi.nix fills in @PITAYA@.
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

const PITAYA: { baseUrl: string; tokenCommand: string; defaultModel: string; defaultContext: number } = @PITAYA@;

// llm-proxy's own guess for entries whose server does not report
// input_modalities (LlmProxy.Models.vision_name?); kept in step with it.
const VISION_HINTS = ["vl", "vision", "llava", "bakllava", "minicpm-v", "gemma-3", "pixtral", "ministral-3",
  "devstral", "mistral-small-3.2", "qwen4"];

const cache = join(process.env.XDG_CACHE_HOME || join(homedir(), ".cache"), "pi", "pitaya-models.json");

interface Entry {
  id: string;
  context_length?: number;
  architecture?: { input_modalities?: string[] };
}

function model(entry: Entry) {
  const contextWindow = entry.context_length || PITAYA.defaultContext;
  const vision = entry.architecture?.input_modalities
    ? entry.architecture.input_modalities.includes("image")
    : VISION_HINTS.some((hint) => entry.id.toLowerCase().includes(hint));
  return {
    id: entry.id,
    name: entry.id,
    input: (vision ? ["text", "image"] : ["text"]) as ("text" | "image")[],
    contextWindow,
    maxTokens: Math.min(32768, Math.floor(contextWindow / 2)),
    // Every preset accepts reasoning_effort; a model without thinking ignores it.
    reasoning: true,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    compat: { thinkingFormat: "openai", supportsReasoningEffort: true, maxTokensField: "max_tokens" },
  };
}

function cached(): Entry[] {
  try {
    return JSON.parse(readFileSync(cache, "utf8"));
  } catch {
    return [{ id: PITAYA.defaultModel }];
  }
}

async function fetchEntries(token: string, signal: AbortSignal): Promise<Entry[]> {
  const response = await fetch(`${PITAYA.baseUrl}/models`, {
    headers: { Authorization: `Bearer ${token}` },
    signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
  });
  if (!response.ok) throw new Error(`${response.status}`);
  const entries = ((await response.json()).data as Entry[]).map(({ id, context_length, architecture }) => ({
    id,
    context_length,
    architecture,
  }));
  mkdirSync(dirname(cache), { recursive: true });
  writeFileSync(cache, JSON.stringify(entries));
  return entries;
}

export default function (pi: any) {
  pi.registerProvider("pitaya", {
    name: "pitaya",
    baseUrl: PITAYA.baseUrl,
    api: "openai-completions",
    apiKey: `!${PITAYA.tokenCommand}`,
    models: cached().map(model),
    // pi calls this from its cache first (allowNetwork false), then, in the
    // interactive and RPC modes, from the network with apiKey resolved into
    // credential.key. Print mode and --list-models stop at the cache.
    async refreshModels(context: { allowNetwork: boolean; signal: AbortSignal; credential?: { key?: string } }) {
      const token = context.credential?.key;
      if (!context.allowNetwork || !token) return cached().map(model);
      try {
        return (await fetchEntries(token, context.signal)).map(model);
      } catch {
        return cached().map(model);
      }
    },
  });
}
