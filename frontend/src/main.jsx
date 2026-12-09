import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App.jsx";
import { createApi } from "./api.js";
import { createMockApi } from "./mockApi.js";
import "./styles.css";

const params = new URLSearchParams(window.location.search);
const startInDemo = params.get("mock") === "1";

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <App
      initialApi={startInDemo ? createMockApi({ voiceState: params.get("voice") || "standby" }) : createApi()}
      makeDemoApi={createMockApi}
    />
  </StrictMode>,
);
