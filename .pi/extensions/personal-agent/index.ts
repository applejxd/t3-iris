import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";
import { attachPersonalAgentRuntime } from "./core.mjs";

export const personalAgentSchemas = {
  personalMemory: Type.Object({
    action: StringEnum(["status", "apply", "propose", "list_candidates", "promote_candidate", "dismiss_candidate"]),
    target: Type.Optional(StringEnum(["user", "memory"])),
    operations: Type.Optional(Type.Array(Type.Object({
      action: StringEnum(["add", "patch", "remove"]),
      content: Type.Optional(Type.String()),
      old_text: Type.Optional(Type.String()),
    }), { minItems: 1 })),
    content: Type.Optional(Type.String()),
    source: Type.Optional(Type.String()),
    id: Type.Optional(Type.String()),
  }),
  personalFollowup: Type.Object({
    action: StringEnum(["list", "add", "complete", "cancel", "reschedule"]),
    includeCompleted: Type.Optional(Type.Boolean()),
    dueOnly: Type.Optional(Type.Boolean()),
    id: Type.Optional(Type.String()),
    due: Type.Optional(Type.String({ description: "Local YYYY-MM-DD or YYYY-MM-DD HH:MM" })),
    title: Type.Optional(Type.String()),
    thread_link: Type.Optional(Type.String()),
    note: Type.Optional(Type.String()),
  }),
  personalHeartbeat: Type.Object({
    action: StringEnum(["status", "record_run"]),
    kind: Type.Optional(StringEnum(["morning", "evening", "weekly", "event"])),
    summary: Type.Optional(Type.String()),
  }),
};

export default function (pi: ExtensionAPI) {
  attachPersonalAgentRuntime(pi, { schemas: personalAgentSchemas });
}
