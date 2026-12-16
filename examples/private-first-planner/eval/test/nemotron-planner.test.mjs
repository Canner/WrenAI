import test from "node:test";
import assert from "node:assert/strict";
import { NemotronPlannerTransport } from "../nemotron-planner.mjs";

test("120B planner sends the requested model and preserves tool history", async () => {
  const model = "nvidia/nemotron-3.5-super-vl-120b-a12b";
  const args = { result_ref: "r1", assessment: "Matches the request" };
  const message = {
    role: "assistant",
    content: null,
    tool_calls: [
      {
        id: "c1",
        type: "function",
        function: { name: "finish_result", arguments: JSON.stringify(args) },
      },
    ],
  };
  const requests = [];
  const planner = new NemotronPlannerTransport({
    apiKey: "offline",
    model,
    fetchImpl: async (_, options) => {
      requests.push(JSON.parse(options.body));
      return Response.json({
        choices: [{ finish_reason: "tool_calls", message }],
      });
    },
  });
  const first = await planner.decide({ input: [], instructions: "test" });
  assert.deepEqual(first.call.args, args);
  await planner.decide({
    input: [
      ...first.output,
      { type: "function_call_output", call_id: "c1", output: "retry" },
    ],
    instructions: "test",
  });
  assert.equal(requests[0].model, model);
  assert.deepEqual(requests[1].messages.slice(1), [
    message,
    { role: "tool", tool_call_id: "c1", content: "retry" },
  ]);
});
