import { plannerTools } from "./cloud-model-planner.mjs";
export function chatHistory(input, instructions) {
  const messages = [{ role: "system", content: instructions }];
  for (const item of input) {
    if (item.role === "user")
      messages.push({ role: "user", content: item.content });
    else if (item.type === "function_call")
      messages.push(
        item.nemotron_message ?? {
          role: "assistant",
          content: null,
          tool_calls: [
            {
              id: item.call_id,
              type: "function",
              function: { name: item.name, arguments: item.arguments },
            },
          ],
        },
      );
    else if (item.type === "function_call_output")
      messages.push({
        role: "tool",
        tool_call_id: item.call_id,
        content: item.output,
      });
    else throw Error("planner_unknown_history_item");
  }
  return messages;
}
export class NemotronPlannerTransport {
  calls = [];
  constructor({
    apiKey,
    model = "nvidia/nemotron-3.5-lightning-30b-a3b",
    fetchImpl = fetch,
    timeoutMs = 60000,
    observeRequest = () => {},
    observeResponse = () => {},
  }) {
    if (!apiKey || !model.startsWith("nvidia/") || !model.includes("nemotron"))
      throw Error("invalid_planner_configuration");
    Object.assign(this, {
      apiKey,
      model,
      fetchImpl,
      timeoutMs,
      observeRequest,
      observeResponse,
    });
  }
  async decide({ input, instructions, signal, tools = plannerTools }) {
    const start = performance.now(),
      record = { status: "started", model: this.model };
    this.calls.push(record);
    const payload = {
      model: this.model,
      messages: chatHistory(input, instructions),
      tools: tools.map(({ type, name, description, strict, parameters }) => ({
        type,
        function: { name, description, strict, parameters },
      })),
      tool_choice: "required",
      parallel_tool_calls: false,
      max_tokens: 4096,
      stream: false,
      chat_template_kwargs: { enable_thinking: true },
    };
    try {
      await this.observeRequest(payload);
      const response = await this.fetchImpl(
        "https://integrate.api.nvidia.com/v1/chat/completions",
        {
          method: "POST",
          redirect: "error",
          headers: {
            Authorization: "Bearer " + this.apiKey,
            "Content-Type": "application/json",
          },
          body: JSON.stringify(payload),
          signal: AbortSignal.any([
            AbortSignal.timeout(this.timeoutMs),
            ...(signal ? [signal] : []),
          ]),
        },
      );
      record.http_status = response.status;
      if (!response.ok) throw Error("planner_http_" + response.status);
      const reader = response.body.getReader();
      let bytes = 0;
      const chunks = [];
      try {
        while (true) {
          const part = await reader.read();
          if (part.done) break;
          bytes += part.value.length;
          if (bytes > 512 * 1024) {
            await reader.cancel();
            throw Error("planner_response_limit");
          }
          chunks.push(Buffer.from(part.value));
        }
      } finally {
        reader.releaseLock();
      }
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      record.provider_usage = body.usage ?? null;
      record.usage = body.usage
        ? {
            input_tokens: body.usage.prompt_tokens ?? null,
            output_tokens: body.usage.completion_tokens ?? null,
          }
        : null;
      record.returned_model = body.model ?? null;
      record.provider_response_id = body.id ?? null;
      record.finish_reason = body.choices?.[0]?.finish_reason ?? null;
      await this.observeResponse(body);
      const message = body.choices?.[0]?.message,
        calls = message?.tool_calls;
      if (record.finish_reason !== "tool_calls" || calls?.length !== 1)
        throw Error("planner_invalid_tool_output");
      const tool = calls[0],
        definition =
          tools.find((x) => x.name === tool.function?.name) ??
          plannerTools.find((x) => x.name === tool.function?.name);
      if (
        !definition ||
        tool.type !== "function" ||
        typeof tool.id !== "string" ||
        !tool.id
      )
        throw Error("planner_unknown_tool");
      const args = JSON.parse(tool.function.arguments),
        fields = Object.keys(definition.parameters.properties);
      if (
        !args ||
        Object.keys(args).length !== fields.length ||
        fields.some((k) =>
          k === "output_columns"
            ? !Array.isArray(args[k]) ||
              args[k].length < 1 ||
              args[k].length > 20 ||
              args[k].some((v) => typeof v !== "string" || !v.trim())
            : typeof args[k] !== "string" || !args[k].trim(),
        )
      )
        throw Error("planner_invalid_arguments");
      const output = {
        type: "function_call",
        call_id: tool.id,
        name: tool.function.name,
        arguments: tool.function.arguments,
        nemotron_message: message,
      };
      record.status = "completed";
      return {
        output: [output],
        call: { name: output.name, args, call_id: tool.id },
      };
    } catch (e) {
      record.status = "failed";
      record.error = e.message?.startsWith("planner_")
        ? e.message
        : e.name === "TimeoutError"
          ? "planner_timeout"
          : "planner_transport_failed";
      throw Error(record.error);
    } finally {
      record.elapsed_ms = Math.round(performance.now() - start);
    }
  }
}
