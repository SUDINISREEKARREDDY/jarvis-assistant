import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Every test starts clean, whatever the previous one did or how it failed: unmount
// everything, empty both storages, and undo spies (e.g. on Storage.prototype.setItem).
// App itself also ignores work that finishes after it has unmounted (see App.jsx, `alive`).
afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  window.localStorage.clear();
  vi.restoreAllMocks();
});
