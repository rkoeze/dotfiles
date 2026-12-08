import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

function isSupportedEndpoint(model: ExtensionContext["model"]) {
  const baseUrl = model?.baseUrl?.replace(/\/+$/, "");
  switch (model?.provider) {
    case "openai":
      return model.api === "openai-responses" && baseUrl === "https://api.openai.com/v1";
    case "openai-codex":
      return model.api === "openai-codex-responses" && baseUrl === "https://chatgpt.com/backend-api";
    default:
      return false;
  }
}

export default function fast(pi: ExtensionAPI) {
  let enabled = false;

  pi.registerCommand("fast", {
    description: "Toggle OpenAI Fast mode (higher usage): /fast [on|off]",
    handler: async (args, ctx) => {
      if (!isSupportedEndpoint(ctx.model)) {
        if (ctx.hasUI) ctx.ui.notify("Select a model on the standard OpenAI or Codex Responses endpoint to use /fast.", "warning");
        return;
      }
      const arg = args.trim().toLowerCase();
      if (arg !== "" && arg !== "on" && arg !== "off") {
        if (ctx.hasUI) ctx.ui.notify("Usage: /fast [on|off]", "warning");
        return;
      }
      enabled = arg === "" ? !enabled : arg === "on";
      if (ctx.hasUI) ctx.ui.notify(`${ctx.model?.provider} fast mode ${enabled ? "on" : "off"}.`, "info");
    },
  });

  pi.on("before_provider_request", ({ payload }, { model }) => {
    if (!enabled || !isSupportedEndpoint(model)) return;
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return;
    if (!("model" in payload) || payload.model !== model?.id || "service_tier" in payload) return;
    // OpenAI calls the Fast service tier "priority" on the wire.
    return { ...payload, service_tier: "priority" };
  });
}
