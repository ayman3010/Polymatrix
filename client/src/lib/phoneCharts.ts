import { Tooltip, YAxis } from "recharts";

// Phones: every Recharts chart in the app hides its Y axes (the plot takes the full width), and its tooltip
// rides along the top of the plot above the finger instead of under it. One place, so each chart does not
// need its own phone code. Charts that set these props themselves keep their own values.
export function setUpPhoneCharts() {
  if (!window.matchMedia("(max-width: 767px)").matches) return;
  const yAxis = YAxis as unknown as { defaultProps: Record<string, unknown> };
  yAxis.defaultProps = { ...yAxis.defaultProps, hide: true };
  const tooltip = Tooltip as unknown as { defaultProps: Record<string, unknown> };
  tooltip.defaultProps = {
    ...tooltip.defaultProps,
    position: { y: 0 },
    allowEscapeViewBox: { x: false, y: true },
    cursor: { stroke: "hsl(var(--foreground))", strokeOpacity: 0.5, strokeWidth: 1 },
  };
}
