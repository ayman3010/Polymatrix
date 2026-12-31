import { useEffect, useState } from "react";
import { Capacitor } from "@capacitor/core";
import { Haptics, ImpactStyle } from "@capacitor/haptics";
import { Keyboard } from "@capacitor/keyboard";

// True inside the iPhone app (Capacitor shell), false in a browser.
const isNativeApp = Capacitor.isNativePlatform();

// iPhone app setup: hide the grey Previous / Next / Done bar above the keyboard (a web-page look).
export function setUpNativeApp() {
  if (!isNativeApp) return;
  Keyboard.setAccessoryBarVisible({ isVisible: false }).catch(() => {});
}

// A light tap on the iPhone. It does nothing in a browser.
export function haptic(style: "light" | "medium" = "light") {
  if (!isNativeApp) return;
  Haptics.impact({ style: style === "medium" ? ImpactStyle.Medium : ImpactStyle.Light }).catch(() => {});
}

const PHONE_QUERY = "(max-width: 767px)";

// True on a phone-size screen (under the md breakpoint), where the app layout applies.
export function useIsPhone() {
  const [isPhone, setIsPhone] = useState(() => window.matchMedia(PHONE_QUERY).matches);
  useEffect(() => {
    const media = window.matchMedia(PHONE_QUERY);
    const onChange = () => setIsPhone(media.matches);
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, []);
  return isPhone;
}
