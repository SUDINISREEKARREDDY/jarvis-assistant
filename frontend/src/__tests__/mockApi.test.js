import { describe, expect, it } from "vitest";
import { createMockApi } from "../mockApi.js";

describe("demo api", () => {
  it("follows the opt-in contract", async () => {
    const api = createMockApi({ delayMs: 0 });
    const s = await api.createSession();
    await api.chat(s.session_id, "hello");
    expect((await api.listConversations()).items).toEqual([]);
    expect((await api.endSession(s.session_id)).question).toBe("Would you like to save this conversation?");
    await expect(api.chat(s.session_id, "more")).rejects.toMatchObject({ code: "session_ended" });
    const r = await api.decide(s.session_id, true);
    expect(r).toMatchObject({ saved: true, message_count: 2, created: true });
    await expect(api.decide(s.session_id, true)).rejects.toMatchObject({ status: 404 });
    expect(() => api.decide(s.session_id, "yes")).toThrow(TypeError);
    const empty = await api.createSession(r.conversation_id);
    expect((await api.endSession(empty.session_id)).state).toBe("discarded");
  });
});
