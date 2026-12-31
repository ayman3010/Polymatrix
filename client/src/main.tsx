import { createRoot } from "react-dom/client";
import App from "./App";
import "./index.css";
import { setUpNativeApp } from "@/lib/native";
import { setUpPhoneCharts } from "@/lib/phoneCharts";

setUpNativeApp();

// Log page errors to the console; nothing is shown over the app. Error events without an error
// object (such as the harmless "ResizeObserver loop" notice from chart containers) are named as such.
window.addEventListener("error", (event) => {
  console.warn("[page error]", event.error ?? event.message ?? "error event without details");
});
window.addEventListener("unhandledrejection", (event) => {
  console.warn("[unhandled rejection]", event.reason);
});
setUpPhoneCharts();

createRoot(document.getElementById("root")!).render(<App />);
