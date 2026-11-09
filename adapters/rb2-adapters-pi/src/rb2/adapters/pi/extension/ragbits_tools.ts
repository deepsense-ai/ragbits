/**
 * ragbits tool bridge — the Pi extension `rb2-adapters-pi` loads into every `pi --mode rpc` it starts.
 *
 * Pi has no MCP and no other way to hand it a tool from outside the process, so a turn's ragbits tool
 * specs reach it as Pi custom tools registered here (ADR 0249). The adapter writes the turn's tool
 * manifest — `[{name, description, parameters}]`, the parameters plain JSON Schema, which Pi validates
 * natively — to a file and names it in RAGBITS_PI_TOOLS.
 *
 * A call runs in the ragbits process, not here: `execute` asks the RPC client through the extension UI
 * sub-protocol (`ctx.ui.input`, an `extension_ui_request` on stdout answered by an
 * `extension_ui_response` on stdin) and returns what it answers. One pipe, no port, nothing to
 * authenticate: the only party that can answer is the process that started Pi. The turn's abort
 * signal is passed along, so a cancelled turn releases a pending call instead of leaving it hanging.
 *
 * No imports beyond node built-ins on purpose — Pi loads this file with jiti from wherever the wheel
 * installed it, with no node_modules beside it.
 */
import { readFileSync } from "node:fs";

/** The title that marks a UI request as a tool call; `ragbits_adapters_pi.connected_tools.CALL_TITLE`. */
const CALL_TITLE = "ragbits.tool_call";

interface ManifestTool {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
}

interface CallReply {
  text: string;
  isError?: boolean;
}

export default function ragbitsTools(pi: any) {
  const manifestPath = process.env.RAGBITS_PI_TOOLS;
  if (!manifestPath) return;
  const tools: ManifestTool[] = JSON.parse(readFileSync(manifestPath, "utf-8"));
  for (const tool of tools) {
    pi.registerTool({
      name: tool.name,
      label: tool.name,
      description: tool.description,
      parameters: tool.parameters,
      async execute(toolCallId: string, params: unknown, signal: AbortSignal | undefined, _onUpdate: unknown, ctx: any) {
        const request = JSON.stringify({ toolCallId, name: tool.name, arguments: params ?? {} });
        const reply: string | undefined = await ctx.ui.input(CALL_TITLE, request, { signal });
        if (reply === undefined) {
          throw new Error(signal?.aborted ? `${tool.name} was cancelled` : `${tool.name} got no answer from the host`);
        }
        const result: CallReply = JSON.parse(reply);
        // Pi marks a tool result as failed only when execute throws.
        if (result.isError) throw new Error(result.text);
        return { content: [{ type: "text", text: result.text }], details: {} };
      },
    });
  }
}
